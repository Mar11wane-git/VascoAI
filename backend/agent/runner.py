"""
The Vasco agent loop: plan -> call tools -> observe -> repeat -> answer.

`run_agent` is an async generator of JSON-serialisable events, streamed to the
browser as Server-Sent Events:

    start        {run_id, provider, model, tools}
    reasoning    {text}                      model thinking (delta)
    text         {text}                      answer text (delta)
    tool_start   {id, name, label, icon, args, step}
    tool_end     {id, ok, summary, preview, duration_ms, sources, image_url, video}
    status       {message}                   transient (waiting, retrying)
    notice       {message}
    done         {content, sources, steps, tool_calls, usage, cost_usd, status, elapsed_ms, provider_used, model_used}
    error        {message, code, retry_after}

Guarantees of a run:
  - global time limit (AGENT_TIMEOUT_S): past it the run ends with what it has; when little time is left
    the model is asked to answer instead of calling more tools;
  - cancellation: the Stop button flags the run in the database, checked every ~2 s (also while tools run);
  - tool budget: per run, per step, and per user per day (tool calls and media);
  - tools of one step run in parallel with a concurrency cap, per-tool timeouts and identical calls merged;
  - transient provider errors (rate limit, overload, 5xx, network) are retried with backoff, only before
    any text was streamed (a retry would otherwise repeat it);
  - one error vocabulary for every provider (`code` = ProviderError.kind);
  - each run is recorded (agent_runs) with tokens, estimated cost, status and error code, and logged.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import datetime as dt
import json
import logging
import os
import random
import time
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import httpx

from backend import hosting, monitoring, security
from backend.agent import runs
from backend.agent.llm import BaseAdapter, ProviderError, ToolCall, build_adapter, provider_error_from_transport
from backend.agent.pricing import estimate_cost
from backend.agent.tools import TOOLS, ToolOutput, available_tools, execute_tool
from backend.ai_providers import _call_yqcloud_fast
from backend.darija import (
    AUTO_MULTILINGUAL_AND_DARIJA_PROMPT,
    DARIJA_DETECTED_PROMPT,
    detect_conversation_language,
)
from backend.observability import log_event

log = logging.getLogger("vasco.agent")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


MAX_STEPS = 8
# Whole run. Never longer than the host allows (with time left to send the final events and save the run):
# on Vercel an AGENT_TIMEOUT_S above the function's max duration would get the stream cut mid-answer.
AGENT_TIMEOUT_S = hosting.cap(_env_int("AGENT_TIMEOUT_S", 240), margin=30)
VOICE_TIMEOUT_S = hosting.cap(_env_int("AGENT_VOICE_TIMEOUT_S", 60), margin=30)  # spoken answers come quickly
ANSWER_RESERVE_S = 25          # time kept for the final answer: no new tool round past this point
MAX_TOOL_CALLS_PER_RUN = _env_int("AGENT_MAX_TOOL_CALLS", 16)
MAX_CALLS_PER_STEP = 8
TOOL_CONCURRENCY = 4
HEAVY_TOOLS = {"fetch_url", "generate_image", "create_video", "run_python"}
HEAVY_CONCURRENCY = 2
TOOL_TIMEOUTS = {"calculator": 5, "get_datetime": 5, "web_search": 20, "fetch_url": 25,
                 "generate_image": 30, "create_video": 30, "run_python": 40}
TOOL_CALLS_PER_DAY = _env_int("AGENT_TOOL_CALLS_PER_DAY", 300)   # per user
MEDIA_PER_DAY = _env_int("AGENT_MEDIA_PER_DAY", 40)              # images; a video counts as 4
MEDIA_COST = {"generate_image": 1, "create_video": 4}
RETRY_MAX = 2
RETRY_BASE_S = 1.5
RETRY_MAX_WAIT_S = 20.0
CANCEL_POLL_S = 2.0


class AgentTimeout(Exception):
    pass


class AgentCancelled(Exception):
    pass
FINAL_STEP_NOTE = (
    "[System note] Tool-use budget reached for this request. Do not call any more tools: "
    "write your final answer now using the information gathered so far, and say clearly if something "
    "could not be verified."
)


def build_compact_system_prompt(custom: str, use_darija: bool, image_hint: bool) -> str:
    """Short prompt for small local models: on a CPU every prompt token costs ~50 ms to read."""
    today = dt.datetime.now().strftime("%A %d %B %Y")
    prompt = (
        f"You are Vasco, an AI agent. Today is {today}.\n"
        "RULES:\n"
        "1. If the user asks for ANY number to compute (loan, percentage, total, conversion), you MUST call the "
        "calculator tool first, once per number, BEFORE writing the answer. Never compute in your head.\n"
        "2. For news, current facts, prices or people: call web_search first (kind='news' for news, no dates in the query).\n"
        "3. Simple or conversational message: answer directly, no tools.\n"
        "4. Only cite links returned by web_search. Never invent a source, URL or number.\n"
        "5. Answer in the user's language (French, Moroccan Darija, Arabic or English), short, in markdown. "
        "Never use LaTeX: write formulas as plain text.\n"
    )
    if use_darija:
        prompt += "- The user writes in Moroccan Darija: answer naturally in Darija, preferably in Arabic script.\n"
    if image_hint:
        prompt += "- The user wants an image: use generate_image with a detailed English prompt.\n"
    if custom.strip():
        prompt += f"\nUser instructions:\n{custom.strip()}\n"
    return prompt


def build_system_prompt(custom: str, tool_names: List[str], use_darija: bool, image_hint: bool) -> str:
    today = dt.datetime.now().strftime("%A %d %B %Y")
    tool_lines = "\n".join(f"- {n}: {TOOLS[n].description}" for n in tool_names)
    prompt = f"""You are **Vasco**, an autonomous AI agent. Today is {today}.

You solve the user's request end to end by reasoning and using tools, then give a clear, well-structured final answer.

## How you work
1. Understand what the user actually needs. If the request is simple or conversational, just answer — don't use tools for the sake of it.
2. For anything factual, current, numeric or verifiable, use your tools instead of guessing. Your training data is out of date: for news, prices, scores, releases, laws, people or anything time-sensitive, search first.
   Never do arithmetic in your head: every number you report that comes from a calculation (totals, interest, percentages, conversions) must come from a calculator or run_python result. Plan all the calculations you will need and make those calls together.
3. Break multi-part tasks into steps. You may call several independent tools at once (in parallel).
4. Read tool results critically. If results are thin or conflicting, refine the query, or read the most relevant page with fetch_url.
5. Stop as soon as you have enough to answer well. Never invent tool results, URLs, quotes or numbers.
6. For "latest news" / "today" questions, report the most recent items you found, each with its date and source. Never answer that there is no news: if nothing is from today, give the latest items and say when they were published.

## Tools available
{tool_lines}

## Final answer
- Answer in the user's language (see language rules below).
- Lead with the answer, then the supporting details. Use markdown headings, lists and tables when they help; keep casual replies short.
- When you used web sources, cite them inline as markdown links, e.g. [Le Monde](https://...).
- For code, give complete, runnable code in fenced blocks with the language tag. Single-file HTML/CSS/JS apps can be previewed live by the user.
- Do not use LaTeX ($...$, \\[...\\]): the chat does not render it. Write formulas in plain text or inline code, e.g. `M = P·r / (1 − (1+r)^−n)`.
- If something could not be verified, say so plainly.
"""
    if image_hint and "generate_image" in tool_names:
        prompt += "\nThe user has switched on image mode: they want an image. Use generate_image with a rich English prompt.\n"
    if custom.strip():
        prompt += f"\n## Instructions from the user (follow them)\n{custom.strip()}\n"
    prompt += f"\n{AUTO_MULTILINGUAL_AND_DARIJA_PROMPT}"
    if use_darija:
        prompt += f"\n{DARIJA_DETECTED_PROMPT}"
    return prompt


def _args_for_display(args: Any) -> Dict[str, Any]:
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except json.JSONDecodeError:
            return {"raw": args[:500]}
    if not isinstance(args, dict):
        return {}
    shown = {}
    for k, v in args.items():
        shown[k] = v if not isinstance(v, str) or len(v) <= 4000 else v[:4000] + "…"
    return shown


def _repair_tool_name(name: str, allowed: List[str]) -> str:
    """Small models sometimes leak channel tokens into names (e.g. 'web_searchcommentary')."""
    name = (name or "").strip()
    if name in allowed:
        return name
    for candidate in sorted(allowed, key=len, reverse=True):
        if name.startswith(candidate) or name.endswith(candidate):
            return candidate
    return name


class _Clock:
    """Deadline and cancellation of one run."""

    def __init__(self, timeout_s: float, watch: runs.CancelWatch) -> None:
        self.deadline = time.monotonic() + timeout_s
        self.timeout_s = timeout_s
        self.watch = watch

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    async def check(self, force: bool = False) -> None:
        if await self.watch.poll(force):
            raise AgentCancelled()
        if self.remaining() <= 0:
            raise AgentTimeout()

    async def wait_for(self, aw, slice_s: float = CANCEL_POLL_S):
        """Awaits `aw`, checking the deadline and the cancel flag every `slice_s` seconds."""
        task = asyncio.ensure_future(aw)
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=max(0.05, min(slice_s, self.remaining())))
                if done:
                    return task.result()
                await self.check()
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task

    async def sleep(self, seconds: float) -> None:
        await self.wait_for(asyncio.sleep(seconds))


async def _guarded(agen: AsyncIterator[Dict[str, Any]], clock: _Clock) -> AsyncIterator[Dict[str, Any]]:
    """Events of a provider stream, interrupted by the deadline or a cancel request."""
    try:
        while True:
            try:
                item = await clock.wait_for(agen.__anext__())
            except StopAsyncIteration:
                return
            # Also between events: a fast stream never waits long enough for wait_for to look at the flag.
            # (CancelWatch reads the database at most every CANCEL_POLL_S seconds.)
            await clock.check()
            yield item
    finally:
        with contextlib.suppress(BaseException):
            await agen.aclose()


async def _turn_with_retries(adapter: BaseAdapter, tools, clock: _Clock) -> AsyncIterator[Dict[str, Any]]:
    """One model turn. Transient failures are retried (backoff, or the provider's Retry-After) as long as
    nothing was streamed yet, the provider's SDK doesn't already retry, and the wait fits the deadline."""
    attempt = 0
    while True:
        produced = False
        try:
            async for ev in _guarded(adapter.stream_turn(tools), clock):
                if ev.get("type") in ("text", "reasoning"):
                    produced = True
                yield ev
            return
        except ProviderError as e:
            err = e
        except httpx.TransportError as e:
            err = provider_error_from_transport(e, adapter.provider_label)
        err.provider = err.provider or adapter.provider_label
        err.model = err.model or getattr(adapter, "model", "")
        if produced or not err.retryable or adapter.sdk_retries or attempt >= RETRY_MAX:
            raise err
        delay = err.retry_after if err.retry_after is not None else RETRY_BASE_S * 2 ** attempt + random.uniform(0, 0.5)
        if delay > RETRY_MAX_WAIT_S or delay > clock.remaining() - ANSWER_RESERVE_S:
            raise err
        attempt += 1
        log_event("provider_retry", logging.WARNING, provider=err.provider, model=err.model, kind=err.kind,
                  status=err.status, attempt=attempt, delay_s=round(delay, 1))
        yield {"type": "status", "message": f"{adapter.provider_label} : {_retry_reason(err.kind)} — "
                                            f"nouvel essai dans {int(delay + 0.999)} s ({attempt}/{RETRY_MAX})…"}
        await clock.sleep(delay)


def _retry_reason(kind: str) -> str:
    return {"rate_limit": "trop de requêtes", "overloaded": "service surchargé", "server": "erreur du serveur",
            "timeout": "pas de réponse", "network": "connexion perdue"}.get(kind, "erreur temporaire")


def _call_key(call: ToolCall) -> str:
    args = call.arguments
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except json.JSONDecodeError:
            return f"{call.name}:{args}"
    return f"{call.name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"


class _ToolRunner:
    """Runs the tool calls of one step: budget, per-user daily quotas, de-duplication, concurrency caps,
    per-tool timeouts, results streamed as they finish."""

    def __init__(self, tool_names: List[str], user_id: Optional[str], clock: _Clock) -> None:
        self.tool_names = tool_names
        self.user_id = user_id
        self.clock = clock
        self.calls_made = 0
        self.used: collections.Counter = collections.Counter()
        self.sem = asyncio.Semaphore(TOOL_CONCURRENCY)
        self.heavy_sem = asyncio.Semaphore(HEAVY_CONCURRENCY)
        self.quota_hit = False

    def budget_left(self) -> int:
        return MAX_TOOL_CALLS_PER_RUN - self.calls_made

    async def _quota(self, name: str) -> Optional[ToolOutput]:
        """None if this user may run the tool now, else the refusal the model will read."""
        if not self.user_id:
            return None
        ok = await asyncio.to_thread(security.consume, "tools-day", self.user_id, TOOL_CALLS_PER_DAY, 86400)
        if ok and name in MEDIA_COST:
            ok = await asyncio.to_thread(security.consume, "media-day", self.user_id, MEDIA_PER_DAY, 86400,
                                         MEDIA_COST[name])
            if not ok:
                await asyncio.to_thread(security.consume, "tools-day", self.user_id, TOOL_CALLS_PER_DAY, 86400, -1)
        if ok:
            return None
        self.quota_hit = True
        return ToolOutput(content=f"Refused: this user's daily quota for {name} is used up. Do not call it again; "
                                  "answer with what you have and tell the user they can try again tomorrow.",
                          ok=False, summary="Quota quotidien atteint")

    async def _run_one(self, call: ToolCall) -> Tuple[ToolOutput, int]:
        refused = await self._quota(call.name)
        if refused:
            return refused, 0
        timeout = max(3.0, min(TOOL_TIMEOUTS.get(call.name, 45), self.clock.remaining() - 10))
        sem = self.heavy_sem if call.name in HEAVY_TOOLS else self.sem
        async with sem:
            started = time.perf_counter()
            out = await execute_tool(call.name, call.arguments, self.tool_names, timeout_s=timeout)
            return out, int((time.perf_counter() - started) * 1000)

    async def run(self, calls: List[ToolCall]) -> AsyncIterator[Tuple[ToolCall, ToolOutput, int]]:
        allowed = min(MAX_CALLS_PER_STEP, max(0, self.budget_left()))
        primaries: Dict[str, ToolCall] = {}
        duplicates: Dict[str, List[ToolCall]] = collections.defaultdict(list)
        for i, call in enumerate(calls):
            if i >= allowed:
                yield call, ToolOutput(
                    content="Skipped: too many tool calls for this request. Use the results you already have.",
                    ok=False, summary="Ignoré (trop d'appels)"), 0
                continue
            key = _call_key(call)
            if key in primaries:
                duplicates[key].append(call)  # same tool, same arguments: run once
            else:
                primaries[key] = call
        tasks = {asyncio.ensure_future(self._run_one(c)): k for k, c in primaries.items()}
        try:
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, timeout=max(0.05, min(CANCEL_POLL_S, self.clock.remaining())),
                                                   return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    key = tasks[task]
                    out, ms = task.result()
                    for call in [primaries[key]] + duplicates[key]:
                        self.calls_made += 1
                        self.used[call.name] += 1
                        yield call, out, ms
                if pending:
                    await self.clock.check()
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            for task in tasks:
                with contextlib.suppress(BaseException):
                    await task


async def run_agent(*, provider: str, model: str, messages: List[Dict[str, Any]],
                    attachments: List[Dict[str, Any]], deep_think: bool, web_search: bool,
                    image_mode: bool, custom_system_prompt: str,
                    max_tool_rounds: Optional[int] = None,
                    fast: bool = False, run_id: Optional[str] = None, user_id: Optional[str] = None,
                    source: str = "chat", timeout_s: Optional[float] = None) -> AsyncIterator[Dict[str, Any]]:
    run_id = run_id or uuid.uuid4().hex[:16]
    started = time.perf_counter()
    tools = available_tools(web=web_search, images=True)
    tool_names = [t.name for t in tools]

    lang = detect_conversation_language(messages)
    if provider in ("ollama", "vasco_llm"):  # small self-hosted models: keep the prompt short
        system = build_compact_system_prompt(custom_system_prompt, bool(lang.get("is_darija")), image_mode)
    else:
        system = build_system_prompt(custom_system_prompt, tool_names, bool(lang.get("is_darija")), image_mode)

    if user_id:
        await asyncio.to_thread(runs.create, run_id, user_id, provider, model, source)
    clock = _Clock(timeout_s or (VOICE_TIMEOUT_S if fast else AGENT_TIMEOUT_S),
                   runs.CancelWatch(run_id if user_id else None, every=CANCEL_POLL_S))
    toolrun = _ToolRunner(tool_names, user_id, clock)

    yield {"type": "start", "run_id": run_id, "provider": provider, "model": model, "tools": tool_names}

    answer_parts: List[str] = []
    sources: List[Dict[str, Any]] = []
    seen_urls = set()
    usage = {"input_tokens": 0, "output_tokens": 0}
    offer_tools: Optional[list] = tools
    step = 0
    status, error_code, error_detail = "running", "", ""
    adapter: Optional[BaseAdapter] = None

    def rounds_allowed() -> int:
        # Read on every step: an adapter may lower it mid-run (e.g. Vasco Cloud falling back to the free API).
        n = min(adapter.max_tool_rounds, MAX_STEPS - 1)
        if max_tool_rounds is not None:  # e.g. voice mode: answer quickly
            n = max(1, min(n, max_tool_rounds))
        return n

    def must_answer_now(next_step: int) -> bool:
        return (next_step > rounds_allowed() or clock.remaining() < ANSWER_RESERVE_S
                or toolrun.budget_left() <= 0 or toolrun.quota_hit and next_step > 1)

    try:
        adapter = build_adapter(provider=provider, model=model, system=system, history=messages,
                                attachments=attachments, deep_think=deep_think)
        if fast:
            adapter.use_fast_mode()

        while step < MAX_STEPS:
            step += 1
            await clock.check(force=True)
            final_turn = must_answer_now(step)
            turn_tools = None if (final_turn and adapter.can_drop_tools) else offer_tools
            hint = adapter.wait_hint(step)
            if hint:
                yield {"type": "status", "message": hint}
            try:
                async for ev in _turn_with_retries(adapter, turn_tools, clock):
                    if ev["type"] == "text":
                        answer_parts.append(ev["text"])
                    yield ev
            except ProviderError as e:
                if e.tools_unsupported and offer_tools:
                    # Model can't call tools (e.g. some local Ollama models): answer directly instead.
                    offer_tools = None
                    step -= 1
                    yield {"type": "notice", "message": "Ce modèle ne supporte pas les outils : réponse directe."}
                    continue
                if provider == "vasco_free" and step == 1:
                    # Free engine unavailable: degrade to the backup gateway (no tools).
                    yield {"type": "notice", "message": "Moteur principal indisponible — bascule sur le moteur de secours (sans outils)."}
                    _, reply = await clock.wait_for(_call_yqcloud_fast(messages, attachments, system))
                    answer_parts.append(reply)
                    yield {"type": "text", "text": reply}
                    break
                raise

            result = adapter.last_result
            for k in usage:
                usage[k] += result.usage.get(k, 0)

            if not result.tool_calls:
                break

            if final_turn:
                if not "".join(answer_parts).strip():
                    yield {"type": "notice", "message": "Limite d'étapes atteinte avant une réponse complète."}
                break

            for call in result.tool_calls:
                call.name = _repair_tool_name(call.name, tool_names)
                spec = TOOLS.get(call.name)
                yield {
                    "type": "tool_start", "id": call.id, "name": call.name, "step": step,
                    "label": spec.label if spec else call.name, "icon": spec.icon if spec else "🛠️",
                    "args": _args_for_display(call.arguments),
                }

            outputs = []
            async for call, out, ms in toolrun.run(result.tool_calls):
                outputs.append((call, out))
                new_sources = []
                for s in out.sources:
                    if s.get("url") and s["url"] not in seen_urls:
                        seen_urls.add(s["url"])
                        sources.append(s)
                        new_sources.append(s)
                yield {
                    "type": "tool_end", "id": call.id, "ok": out.ok, "summary": out.summary,
                    "preview": out.preview[:2000], "duration_ms": ms, "sources": new_sources,
                    "image_url": out.image_url, "video": out.video,
                }
            if toolrun.quota_hit:
                yield {"type": "notice", "message": "Quota quotidien d'outils atteint : réponse avec les informations déjà réunies."}

            # Keep results in the same order as the calls (required by some providers).
            order = {c.id: i for i, c in enumerate(result.tool_calls)}
            outputs.sort(key=lambda pair: order.get(pair[0].id, 0))
            note = FINAL_STEP_NOTE if must_answer_now(step + 1) else ""
            adapter.append_tool_results(result, outputs, note=note)
            if answer_parts and not answer_parts[-1].endswith("\n"):
                answer_parts.append("\n\n")
        status = "ok"

    except AgentCancelled:
        status = "cancelled"
        yield {"type": "notice", "message": "Arrêté à votre demande."}
    except AgentTimeout:
        status, error_code = "timeout", "timeout"
        if "".join(answer_parts).strip():
            yield {"type": "notice", "message": f"Temps maximum atteint ({int(clock.timeout_s)} s) : réponse partielle."}
        else:
            yield {"type": "error", "code": "timeout", "retry_after": None,
                   "message": f"L'agent a dépassé le temps maximum ({int(clock.timeout_s)} s). Réessayez avec une "
                              "demande plus simple ou un modèle plus rapide."}
            status = "timeout"
    except ProviderError as e:
        label = adapter.provider_label if adapter else provider
        message = e.user_message(label, getattr(adapter, "model", model))
        if e.kind == "network" and provider in ("ollama", "vasco_llm"):
            message = (f"Impossible de joindre {label}. Vérifiez qu'Ollama est lancé (ollama serve) "
                       "et l'URL dans « Clés API ».")
        status, error_code, error_detail = "error", e.kind, security.redact(str(e))
        yield {"type": "error", "message": message, "code": e.kind, "retry_after": e.retry_after}
    except (asyncio.CancelledError, GeneratorExit):
        status = "cancelled"  # the browser went away (closed tab, Stop, network)
        raise
    except Exception as e:  # never show internals to the user; the log has them
        status, error_code, error_detail = "error", "internal", security.redact(f"{type(e).__name__}: {e}")
        log.exception("agent run %s crashed", run_id)
        await asyncio.to_thread(monitoring.capture_exception, e, source="agent", where=f"{provider}/{model}",
                                request_id=run_id, user_id=user_id or "")
        yield {"type": "error", "code": "internal", "retry_after": None,
               "message": "Erreur interne de l'agent. Réessayez ; si cela continue, changez de modèle."}
    finally:
        if status == "running":
            status = "cancelled"
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        cost = estimate_cost(provider, getattr(adapter, "model", model), usage["input_tokens"], usage["output_tokens"])
        summary = dict(status=status, duration_ms=elapsed_ms, steps=step, tool_calls=toolrun.calls_made,
                       tools_used=dict(toolrun.used), input_tokens=usage["input_tokens"],
                       output_tokens=usage["output_tokens"], cost_usd=cost, error_code=error_code,
                       error=error_detail)
        log_event("agent_run", logging.WARNING if status in ("error", "timeout") else logging.INFO,
                  run_id=run_id, source=source, provider=provider, model=getattr(adapter, "model", model), **summary)
        if user_id:
            # Synchronous on purpose: when the browser disconnects this runs inside a cancelled task,
            # where awaiting would be interrupted.
            runs.finish(run_id, **summary)

    if status in ("ok", "cancelled") or (status == "timeout" and "".join(answer_parts).strip()):
        yield {
            "type": "done",
            "run_id": run_id,
            "status": status,
            "content": "".join(answer_parts).strip(),
            "sources": sources,
            "steps": step,
            "tool_calls": toolrun.calls_made,
            "usage": usage,
            "cost_usd": cost,
            "elapsed_ms": elapsed_ms,
            "provider_used": adapter.provider_label if adapter else provider,
            "model_used": (adapter.model if adapter else model) if provider != "vasco_free" else "gpt-oss (Vasco Cloud)",
        }
