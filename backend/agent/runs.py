"""
Agent runs kept in the database (table agent_runs): one row per run, so that
  - a run can be cancelled from any server instance (the Stop button calls /api/agent/runs/{id}/cancel),
  - usage and estimated cost can be shown per user and in the admin statistics,
  - failures can be monitored (status, error code, duration).
Every function here is best effort: a database problem never breaks a conversation.
"""
import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional

from backend import db

log = logging.getLogger("vasco.runs")
STATUSES = ("running", "ok", "error", "cancelled", "timeout")


def create(run_id: str, user_id: str, provider: str, model: str, source: str = "chat") -> None:
    try:
        db.execute(
            "INSERT INTO agent_runs (id, user_id, source, provider, model) VALUES (%s,%s,%s,%s,%s)",
            (run_id, user_id, source[:16], provider[:32], model[:120]),
        )
    except db.DatabaseError as e:
        log.warning("run %s not recorded: %s", run_id, e)


def finish(run_id: str, *, status: str, duration_ms: int, steps: int = 0, tool_calls: int = 0,
           tools_used: Optional[Dict[str, int]] = None, input_tokens: int = 0, output_tokens: int = 0,
           cost_usd: Optional[float] = None, error_code: str = "", error: str = "") -> None:
    try:
        db.execute(
            """UPDATE agent_runs SET status=%s, finished_at=NOW(), duration_ms=%s, steps=%s, tool_calls=%s,
               tools_used=%s, input_tokens=%s, output_tokens=%s, cost_usd=%s, error_code=%s, error=%s
               WHERE id=%s AND status='running'""",
            (status, int(duration_ms), steps, tool_calls, json.dumps(tools_used or {})[:500],
             int(input_tokens), int(output_tokens), cost_usd, error_code[:32], (error or "")[:500], run_id),
        )
    except db.DatabaseError as e:
        log.warning("run %s end not recorded: %s", run_id, e)


def request_cancel(run_id: str, user_id: str) -> bool:
    """Asks a running run to stop. Only its owner can; False if it is unknown or already finished."""
    return db.execute(
        "UPDATE agent_runs SET cancel_requested=1 WHERE id=%s AND user_id=%s AND status='running'",
        (run_id, user_id),
    ) > 0


def cancel_requested(run_id: str) -> bool:
    try:
        row = db.query_one("SELECT cancel_requested FROM agent_runs WHERE id=%s", (run_id,))
    except db.DatabaseError:
        return False
    return bool(row and row["cancel_requested"])


class CancelWatch:
    """Polls the cancel flag at most every `every` seconds (one small query, not one per streamed token)."""

    def __init__(self, run_id: Optional[str], every: float = 2.0) -> None:
        self.run_id, self.every = run_id, every
        self.last = 0.0
        self.cancelled = False

    async def poll(self, force: bool = False) -> bool:
        if not self.run_id or self.cancelled:
            return self.cancelled
        now = time.monotonic()
        if force or now - self.last >= self.every:
            self.last = now
            self.cancelled = await asyncio.to_thread(cancel_requested, self.run_id)
        return self.cancelled


# ----------------------------- Statistics -----------------------------
def _percentile(values: List[int], p: float) -> int:
    if not values:
        return 0
    values = sorted(values)
    return values[min(len(values) - 1, int(round(p * (len(values) - 1))))]


def _since(hours: int) -> str:
    return "started_at > NOW() - INTERVAL %s HOUR" % int(hours)


def user_usage(user_id: str, days: int = 30) -> Dict[str, Any]:
    """What one user consumed over the last `days` days (their profile page)."""
    rows = db.query(
        f"""SELECT provider, model, COUNT(*) AS runs, SUM(tool_calls) AS tool_calls,
                   SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens,
                   SUM(cost_usd) AS cost_usd, SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced
            FROM agent_runs WHERE user_id=%s AND {_since(days * 24)}
            GROUP BY provider, model ORDER BY runs DESC""",
        (user_id,),
    )
    models = [{
        "provider": r["provider"], "model": r["model"], "runs": int(r["runs"] or 0),
        "tool_calls": int(r["tool_calls"] or 0), "input_tokens": int(r["input_tokens"] or 0),
        "output_tokens": int(r["output_tokens"] or 0),
        "cost_usd": round(float(r["cost_usd"]), 4) if r["cost_usd"] is not None else None,
        "cost_complete": not int(r["unpriced"] or 0),
    } for r in rows]
    return {
        "days": days,
        "runs": sum(m["runs"] for m in models),
        "tool_calls": sum(m["tool_calls"] for m in models),
        "input_tokens": sum(m["input_tokens"] for m in models),
        "output_tokens": sum(m["output_tokens"] for m in models),
        "cost_usd": round(sum(m["cost_usd"] or 0 for m in models), 4),
        "cost_complete": all(m["cost_complete"] for m in models),
        "by_model": models,
    }


def admin_stats(hours: int = 24) -> Dict[str, Any]:
    """Service health and spend over the last `hours` hours, for the administrators."""
    rows = db.query(
        f"""SELECT user_id, source, provider, model, status, duration_ms, tool_calls, tools_used,
                   input_tokens, output_tokens, cost_usd, error_code
            FROM agent_runs WHERE {_since(hours)} ORDER BY started_at DESC LIMIT 20000""",
    )
    by_status: Dict[str, int] = {}
    errors: Dict[str, int] = {}
    tools: Dict[str, int] = {}
    models: Dict[str, Dict[str, Any]] = {}
    durations = [int(r["duration_ms"] or 0) for r in rows if r["status"] != "running"]
    for r in rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
        if r["error_code"]:
            errors[r["error_code"]] = errors.get(r["error_code"], 0) + 1
        try:
            for name, n in json.loads(r["tools_used"] or "{}").items():
                tools[name] = tools.get(name, 0) + int(n)
        except (ValueError, TypeError, AttributeError):
            pass
        key = f"{r['provider']}/{r['model']}"
        m = models.setdefault(key, {"runs": 0, "errors": 0, "input_tokens": 0, "output_tokens": 0,
                                    "cost_usd": 0.0, "unpriced_runs": 0})
        m["runs"] += 1
        m["errors"] += r["status"] in ("error", "timeout")
        m["input_tokens"] += int(r["input_tokens"] or 0)
        m["output_tokens"] += int(r["output_tokens"] or 0)
        if r["cost_usd"] is None:
            m["unpriced_runs"] += 1
        else:
            m["cost_usd"] = round(m["cost_usd"] + float(r["cost_usd"]), 6)
    finished = sum(n for s, n in by_status.items() if s != "running")
    failed = by_status.get("error", 0) + by_status.get("timeout", 0)
    return {
        "hours": hours,
        "runs": len(rows),
        "active_users": len({r["user_id"] for r in rows}),
        "by_status": by_status,
        "error_rate": round(failed / finished, 4) if finished else 0.0,
        "errors_by_code": dict(sorted(errors.items(), key=lambda kv: -kv[1])),
        "latency_ms": {"p50": _percentile(durations, 0.5), "p95": _percentile(durations, 0.95)},
        "tools": dict(sorted(tools.items(), key=lambda kv: -kv[1])),
        "by_model": dict(sorted(models.items(), key=lambda kv: -kv[1]["runs"])),
        "cost_usd": round(sum(m["cost_usd"] for m in models.values()), 4),
        "tokens": {"input": sum(m["input_tokens"] for m in models.values()),
                   "output": sum(m["output_tokens"] for m in models.values())},
    }
