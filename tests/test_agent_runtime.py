"""Agent runtime: unified errors, retries, global timeout, cancellation, tool budget/quotas/parallelism,
run recording, usage/cost, monitoring endpoints. Providers are replaced by a scripted fake adapter."""
import asyncio
import json
import time
import uuid

import pytest

from backend import db
from backend.agent import pricing, runner, runs
from backend.agent.llm import (BaseAdapter, ProviderError, ToolCall, TurnResult, classify_error,
                               parse_retry_after)
from backend.agent.tools import ToolOutput


# ----------------------------- Fake provider -----------------------------
class FakeAdapter(BaseAdapter):
    """Each item of `script` is one turn: a list of actions run in order.
    ("text", s) | ("sleep", s) | ("raise", ProviderError) | ("calls", [(name, args), ...]) | ("usage", in, out)"""

    provider_label = "Fake"
    can_drop_tools = True

    def __init__(self, script, sdk_retries=False):
        super().__init__("claude-opus-5-5")
        self.script = list(script)
        self.sdk_retries = sdk_retries
        self.attempts = 0
        self.appended = []

    async def stream_turn(self, tools):
        self.attempts += 1
        turn = self.script.pop(0) if self.script else [("text", "fin")]
        result = TurnResult()
        for action in turn:
            kind = action[0]
            if kind == "text":
                result.text += action[1]
                yield {"type": "text", "text": action[1]}
            elif kind == "sleep":
                await asyncio.sleep(action[1])
            elif kind == "stream":  # ("stream", n_chunks, delay): a steady flow of tokens
                for _ in range(action[1]):
                    await asyncio.sleep(action[2])
                    result.text += "mot "
                    yield {"type": "text", "text": "mot "}
            elif kind == "raise":
                raise action[1]
            elif kind == "calls":
                result.tool_calls = [ToolCall(id=f"c{i}", name=n, arguments=a) for i, (n, a) in enumerate(action[1])]
            elif kind == "usage":
                result.usage = {"input_tokens": action[1], "output_tokens": action[2]}
        self.last_result = result

    def append_tool_results(self, result, outputs, note=""):
        self.appended.append((result, outputs, note))


def run(adapter, monkeypatch, **kw):
    monkeypatch.setattr(runner, "build_adapter", lambda **_: adapter)
    params = dict(provider="anthropic", model="claude-opus-5-5", messages=[{"role": "user", "content": "salut"}],
                  attachments=[], deep_think=False, web_search=True, image_mode=False, custom_system_prompt="")
    params.update(kw)

    async def collect():
        return [ev async for ev in runner.run_agent(**params)]
    return asyncio.run(collect())


def of(events, kind):
    return [e for e in events if e["type"] == kind]


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(runner, "RETRY_BASE_S", 0.01)


# ----------------------------- Error vocabulary -----------------------------
@pytest.mark.parametrize("status,message,kind", [
    (401, "Incorrect API key provided", "auth"),
    (429, "You exceeded your current quota, please check your plan and billing details", "quota"),
    (429, "Quota exceeded. Please retry in 17.3s.", "rate_limit"),
    (429, "Rate limit reached for requests", "rate_limit"),
    (402, "Retry after 40s", "rate_limit"),
    (503, "The model is overloaded", "overloaded"),
    (529, "Overloaded", "overloaded"),
    (500, "internal error", "server"),
    (504, "", "timeout"),
    (400, "prompt is too long: 250000 tokens > 200000 maximum", "context_length"),
    (404, "model not found", "not_found"),
    (400, "Invalid value for parameter", "bad_request"),
])
def test_errors_from_every_provider_share_one_vocabulary(status, message, kind):
    assert classify_error(status, message) == kind


def test_retry_after_parsing():
    assert parse_retry_after("12") == 12
    assert parse_retry_after("Please retry in 17.3s.") == pytest.approx(17.3)
    assert parse_retry_after('{"retryDelay": "21s"}') == 21
    assert parse_retry_after(None) is None


def test_user_message_hides_the_raw_provider_text():
    e = ProviderError("OpenAI (401) : Incorrect API key provided: sk-abc***xyz", 401)
    msg = e.user_message("OpenAI")
    assert "Clés API" in msg and "sk-abc" not in msg


# ----------------------------- Retries -----------------------------
def test_transient_error_is_retried_then_answers(monkeypatch):
    adapter = FakeAdapter([[("raise", ProviderError("busy", 503))], [("text", "ok")]])
    events = run(adapter, monkeypatch)
    assert adapter.attempts == 2
    assert any("nouvel essai" in e["message"] for e in of(events, "status"))
    assert of(events, "done")[0]["content"] == "ok"


def test_no_retry_once_text_was_streamed(monkeypatch):
    adapter = FakeAdapter([[("text", "début"), ("raise", ProviderError("busy", 503))]])
    events = run(adapter, monkeypatch)
    assert adapter.attempts == 1 and of(events, "error")[0]["code"] == "overloaded"


def test_permanent_errors_are_not_retried(monkeypatch):
    adapter = FakeAdapter([[("raise", ProviderError("Incorrect API key", 401))]])
    events = run(adapter, monkeypatch)
    err = of(events, "error")[0]
    assert adapter.attempts == 1 and err["code"] == "auth" and "Incorrect" not in err["message"]


def test_long_retry_after_is_not_waited_for(monkeypatch):
    adapter = FakeAdapter([[("raise", ProviderError("slow down", 429, retry_after=90))]])
    events = run(adapter, monkeypatch)
    err = of(events, "error")[0]
    assert adapter.attempts == 1 and err["code"] == "rate_limit" and err["retry_after"] == 90


def test_no_double_retry_when_the_sdk_already_retries(monkeypatch):
    adapter = FakeAdapter([[("raise", ProviderError("busy", 529))]], sdk_retries=True)
    run(adapter, monkeypatch)
    assert adapter.attempts == 1


# ----------------------------- Global timeout -----------------------------
def test_global_timeout_stops_a_stuck_provider(monkeypatch):
    adapter = FakeAdapter([[("sleep", 30)]])
    t = time.monotonic()
    events = run(adapter, monkeypatch, timeout_s=1)
    assert time.monotonic() - t < 4
    assert of(events, "error")[0]["code"] == "timeout"


def test_timeout_keeps_the_partial_answer(monkeypatch):
    adapter = FakeAdapter([[("text", "partiel"), ("sleep", 30)]])
    events = run(adapter, monkeypatch, timeout_s=1)
    done = of(events, "done")[0]
    assert done["status"] == "timeout" and done["content"] == "partiel"


def test_no_new_tool_round_when_time_is_short(monkeypatch):
    monkeypatch.setattr(runner, "ANSWER_RESERVE_S", 100)
    adapter = FakeAdapter([[("calls", [("calculator", {"expression": "2+2"})])]])
    events = run(adapter, monkeypatch, timeout_s=60)
    assert not of(events, "tool_start")  # first turn is already the final one


# ----------------------------- Tools -----------------------------
def test_identical_calls_run_once_and_extra_calls_are_skipped(monkeypatch):
    monkeypatch.setattr(runner, "MAX_CALLS_PER_STEP", 3)
    executed = []
    real = runner.execute_tool

    async def counting(name, args, allowed, timeout_s=45.0):
        executed.append((name, json.dumps(args, sort_keys=True)))
        return await real(name, args, allowed, timeout_s=timeout_s)

    monkeypatch.setattr(runner, "execute_tool", counting)
    calls = [("calculator", {"expression": "6*7"}), ("calculator", {"expression": "6*7"}),
             ("calculator", {"expression": "1+1"}), ("calculator", {"expression": "9-3"})]
    adapter = FakeAdapter([[("calls", calls)], [("text", "42")]])
    events = run(adapter, monkeypatch)
    ends = of(events, "tool_end")
    assert len(executed) == 2 and len(ends) == 4
    assert sum(e["summary"].startswith("Ignoré") for e in ends) == 1
    # results go back to the model in the order of the calls
    assert [c.id for c, _ in adapter.appended[0][1]] == ["c0", "c1", "c2", "c3"]


def test_parallel_tools_respect_the_concurrency_cap(monkeypatch):
    monkeypatch.setattr(runner, "TOOL_CONCURRENCY", 2)
    live, peak = [0], [0]

    async def slow(name, args, allowed, timeout_s=45.0):
        live[0] += 1
        peak[0] = max(peak[0], live[0])
        await asyncio.sleep(0.2)
        live[0] -= 1
        return ToolOutput(content="ok", summary="ok")

    monkeypatch.setattr(runner, "execute_tool", slow)
    calls = [("web_search", {"query": f"q{i}"}) for i in range(6)]
    t = time.monotonic()
    run(FakeAdapter([[("calls", calls)], [("text", "fin")]]), monkeypatch)
    assert peak[0] == 2 and time.monotonic() - t < 1.5


def test_run_budget_forces_an_answer(monkeypatch):
    monkeypatch.setattr(runner, "MAX_TOOL_CALLS_PER_RUN", 2)
    calls = [("calculator", {"expression": "1+1"}), ("calculator", {"expression": "2+2"})]
    adapter = FakeAdapter([[("calls", calls)], [("calls", calls)], [("text", "fin")]])
    events = run(adapter, monkeypatch)
    assert len(of(events, "tool_end")) == 2  # the second round is not executed
    assert adapter.appended[0][2] == runner.FINAL_STEP_NOTE


def test_daily_tool_quota_per_user(client, user, monkeypatch):
    monkeypatch.setattr(runner, "TOOL_CALLS_PER_DAY", 1)
    calls = [("calculator", {"expression": "1+1"}), ("calculator", {"expression": "2+2"})]
    events = run(FakeAdapter([[("calls", calls)], [("text", "fin")]]), monkeypatch, user_id=user["user"]["id"])
    summaries = sorted(e["summary"] for e in of(events, "tool_end"))
    assert summaries[0].startswith("Quota quotidien") or summaries[1].startswith("Quota quotidien")
    assert any("Quota quotidien" in e["message"] for e in of(events, "notice"))


# ----------------------------- Cancellation and recording -----------------------------
def test_cancel_request_stops_the_run(client, user, monkeypatch):
    rid = uuid.uuid4().hex[:16]
    monkeypatch.setattr(runner, "CANCEL_POLL_S", 0.2)
    uid = user["user"]["id"]
    adapter = FakeAdapter([[("text", "je commence"), ("sleep", 30)]])
    monkeypatch.setattr(runner, "build_adapter", lambda **_: adapter)

    async def scenario():
        events = []
        agen = runner.run_agent(provider="anthropic", model="claude-opus-5-5",
                                messages=[{"role": "user", "content": "x"}], attachments=[], deep_think=False,
                                web_search=False, image_mode=False, custom_system_prompt="", run_id=rid,
                                user_id=uid)
        async for ev in agen:
            events.append(ev)
            if ev["type"] == "text":
                await asyncio.to_thread(runs.request_cancel, rid, uid)
        return events

    t = time.monotonic()
    events = asyncio.run(scenario())
    assert time.monotonic() - t < 3
    assert of(events, "done")[0]["status"] == "cancelled"
    assert db.query_one("SELECT status FROM agent_runs WHERE id=%s", (rid,))["status"] == "cancelled"


def test_cancel_stops_a_steadily_streaming_answer(client, user, monkeypatch):
    """Regression (seen in production): tokens arriving without pauses must not hide the cancel flag."""
    rid = uuid.uuid4().hex[:16]
    monkeypatch.setattr(runner, "CANCEL_POLL_S", 0.2)
    uid = user["user"]["id"]
    adapter = FakeAdapter([[("stream", 400, 0.02)]])  # ~8 s of continuous text
    monkeypatch.setattr(runner, "build_adapter", lambda **_: adapter)

    async def scenario():
        events, asked = [], False
        async for ev in runner.run_agent(provider="anthropic", model="claude-opus-5-5",
                                         messages=[{"role": "user", "content": "x"}], attachments=[],
                                         deep_think=False, web_search=False, image_mode=False,
                                         custom_system_prompt="", run_id=rid, user_id=uid):
            events.append(ev)
            if ev["type"] == "text" and not asked:
                asked = True
                await asyncio.to_thread(runs.request_cancel, rid, uid)
        return events

    t = time.monotonic()
    events = asyncio.run(scenario())
    assert time.monotonic() - t < 2
    assert of(events, "done")[0]["status"] == "cancelled" and len(of(events, "text")) < 100


def test_runs_are_recorded_with_tokens_and_cost(client, user, monkeypatch):
    rid = uuid.uuid4().hex[:16]
    uid = user["user"]["id"]
    adapter = FakeAdapter([[("text", "bonjour"), ("usage", 1_000_000, 100_000)]])
    events = run(adapter, monkeypatch, user_id=uid, run_id=rid)
    assert of(events, "done")[0]["cost_usd"] == pytest.approx(6.0)  # 1M in x $4 + 0.1M out x $20
    row = db.query_one("SELECT * FROM agent_runs WHERE id=%s", (rid,))
    assert row["status"] == "ok" and row["input_tokens"] == 1_000_000 and float(row["cost_usd"]) == pytest.approx(6.0)
    usage = client.get("/api/profile/usage", headers=user["headers"]).json()
    assert usage["runs"] >= 1 and usage["cost_usd"] >= 6.0


def test_errors_are_recorded_with_their_code(client, user, monkeypatch):
    rid = uuid.uuid4().hex[:16]
    run(FakeAdapter([[("raise", ProviderError("Incorrect API key", 401))]]), monkeypatch,
        user_id=user["user"]["id"], run_id=rid)
    row = db.query_one("SELECT status, error_code FROM agent_runs WHERE id=%s", (rid,))
    assert row["status"] == "error" and row["error_code"] == "auth"


def test_cancel_endpoint_only_for_the_owner(client, user, other_user):
    rid = uuid.uuid4().hex[:16]
    runs.create(rid, user["user"]["id"], "anthropic", "claude-opus-5-5")
    assert client.post(f"/api/agent/runs/{rid}/cancel", headers=other_user["headers"]).status_code == 404
    assert client.post("/api/agent/runs/not-a-run/cancel", headers=user["headers"]).status_code == 404
    assert client.post(f"/api/agent/runs/{rid}/cancel", headers=user["headers"]).json()["status"] == "cancelling"
    assert runs.cancel_requested(rid)


# ----------------------------- Monitoring -----------------------------
def test_health_and_request_id(client):
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["database"] == "ok"
    assert len(r.headers["x-request-id"]) >= 8


def test_admin_stats(client, user, monkeypatch):
    rid = uuid.uuid4().hex[:16]
    runs.create(rid, user["user"]["id"], "gemini", "gemini-x")
    runs.finish(rid, status="error", duration_ms=1200, error_code="overloaded")
    monkeypatch.setenv("ADMIN_EMAILS", user["email"])
    stats = client.get("/api/admin/stats", headers=user["headers"]).json()
    assert stats["runs"] >= 1 and stats["errors_by_code"].get("overloaded", 0) >= 1
    monkeypatch.setenv("ADMIN_EMAILS", "someone.else@example.com")
    assert client.get("/api/admin/stats", headers=user["headers"]).status_code == 403


# ----------------------------- SSE keep-alive -----------------------------
def test_keepalive_pings_a_silent_stream_without_cancelling_it():
    from backend import main

    async def slow():
        yield {"type": "start"}
        await asyncio.sleep(0.35)  # e.g. a long tool call
        yield {"type": "done"}

    async def collect():
        return [x async for x in main.with_keepalive(slow(), every=0.1)]

    out = asyncio.run(collect())
    assert out[0] == {"type": "start"} and out[-1] == {"type": "done"} and out.count(None) >= 2


# ----------------------------- Pricing -----------------------------
def test_cost_estimates(monkeypatch):
    assert pricing.estimate_cost("vasco_free", "openai", 10**6, 10**6) == 0.0
    assert pricing.estimate_cost("openai", "some-unknown-model", 10**6, 0) is None
    assert pricing.estimate_cost("anthropic", "claude-haiku-5-5", 10**6, 10**6) == pytest.approx(0.6)
    monkeypatch.setenv("MODEL_PRICES", '{"gpt-5": [1, 8]}')
    assert pricing.estimate_cost("openai", "gpt-5-2026-01-01", 10**6, 10**6) == pytest.approx(9.0)
