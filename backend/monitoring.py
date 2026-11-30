"""
Error monitoring, built in (no external service needed).

Unexpected errors from the server (unhandled exceptions, agent crashes) and from the browser (uncaught
errors, crashed React views, reported through POST /api/errors) are grouped by fingerprint in the
`error_events` table: one row per distinct error with its count, first/last time seen and a sample stack.

- Administrators read them at GET /api/admin/errors (and the open count in /api/admin/stats).
- With ALERT_WEBHOOK_URL set (Discord, Slack or any webhook taking JSON), a message is posted the first time
  an error is seen, when a resolved one comes back, and when one reaches 10, 100, 1000 occurrences.

Capturing never raises: monitoring must not turn one error into two.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import traceback
from typing import Any, Dict, List, Optional

import httpx

from backend import db
from backend.security import redact

log = logging.getLogger("vasco.monitoring")

SOURCES = ("server", "agent", "client")
ALERT_AT = {1, 10, 100, 1000, 10000}
MAX_STACK = 4000
RETENTION_DAYS = 30
MAX_ROWS = 1000

_NUMBERS = re.compile(r"\b0x[0-9a-f]+\b|\b[0-9a-f]{12,}\b|\d+", re.I)
_QUOTED = re.compile(r"'[^']{0,200}'|\"[^\"]{0,200}\"")
_ASSET_HASH = re.compile(r"-[A-Za-z0-9_-]{8}\.(js|css)\b")


def _normalize(message: str) -> str:
    """What stays the same between two occurrences of one error (ids, numbers, quoted values removed)."""
    return _NUMBERS.sub("N", _QUOTED.sub("'…'", message or ""))[:300]


def fingerprint(source: str, kind: str, message: str, where: str = "") -> str:
    key = "|".join([source, kind, _normalize(message), _ASSET_HASH.sub(".\\1", where or "")])
    return hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()


def _culprit(exc: BaseException) -> str:
    """The innermost frame in this app's own code ("backend/agent/llm.py:stream_turn")."""
    frames = traceback.extract_tb(exc.__traceback__)
    ours = [f for f in frames if "backend" in f.filename.replace("\\", "/")] or frames
    if not ours:
        return ""
    f = ours[-1]
    path = f.filename.replace("\\", "/")
    path = path[path.rfind("backend/"):] if "backend/" in path else os.path.basename(path)
    return f"{path}:{f.name}"


def capture_exception(exc: BaseException, *, source: str = "server", where: str = "", request_id: str = "",
                      user_id: str = "") -> Optional[str]:
    """Records a server-side exception. Returns its fingerprint (None if it could not be stored)."""
    try:
        stack = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        culprit = _culprit(exc)
        return record(source=source, kind=type(exc).__name__, message=str(exc), where=culprit or where,
                      stack=stack, request_id=request_id, user_id=user_id,
                      fingerprint_where=culprit or where)
    except Exception:  # noqa: BLE001 - monitoring never raises
        log.exception("capture_exception failed")
        return None


def record(*, source: str, kind: str, message: str, where: str = "", stack: str = "", request_id: str = "",
           user_id: str = "", fingerprint_where: Optional[str] = None) -> Optional[str]:
    """Adds one occurrence of an error. Never raises."""
    try:
        source = source if source in SOURCES else "server"
        kind = redact(kind or "Error")[:120]
        message = redact(message or "")[:500]
        where = redact(where or "")[:255]
        stack = redact(stack or "")[-MAX_STACK:]
        fp = fingerprint(source, kind, message, where if fingerprint_where is None else fingerprint_where)
        before = db.query_one("SELECT times_seen, resolved FROM error_events WHERE fingerprint=%s", (fp,))
        params = (fp, source, kind, message, where, stack, request_id[:64], user_id[:32], _release())
        if db.is_postgres():
            db.execute(
                "INSERT INTO error_events (fingerprint, source, kind, message, location, stack, last_request_id, "
                "last_user_id, release_tag) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (fingerprint) DO UPDATE SET times_seen=error_events.times_seen+1, last_seen=CURRENT_TIMESTAMP, "
                "message=EXCLUDED.message, location=EXCLUDED.location, stack=EXCLUDED.stack, "
                "last_request_id=EXCLUDED.last_request_id, last_user_id=EXCLUDED.last_user_id, "
                "release_tag=EXCLUDED.release_tag, resolved=0",
                params,
            )
        else:
            db.execute(
                "INSERT INTO error_events (fingerprint, source, kind, message, location, stack, last_request_id, "
                "last_user_id, release_tag) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE times_seen=times_seen+1, last_seen=CURRENT_TIMESTAMP, message=VALUES(message), "
                "location=VALUES(location), stack=VALUES(stack), last_request_id=VALUES(last_request_id), "
                "last_user_id=VALUES(last_user_id), release_tag=VALUES(release_tag), resolved=0",
                params,
            )
        count = int(before["times_seen"]) + 1 if before else 1
        reopened = bool(before and before["resolved"])
        if count in ALERT_AT or reopened:
            _alert(source, kind, message, where, count, reopened, request_id)
        return fp
    except Exception as e:  # noqa: BLE001 - e.g. database down: the JSON log line still has it
        log.warning("error not recorded (%s): %s %s", type(e).__name__, kind, redact(message)[:200])
        return None


def _release() -> str:
    """Which deployment saw the error (Vercel gives the commit; elsewhere the app version)."""
    sha = os.getenv("VERCEL_GIT_COMMIT_SHA", "") or os.getenv("GIT_COMMIT", "")
    return sha[:12] or os.getenv("VERCEL_DEPLOYMENT_ID", "")[:40]


def _alert(source: str, kind: str, message: str, where: str, count: int, reopened: bool, request_id: str) -> None:
    url = os.getenv("ALERT_WEBHOOK_URL", "").strip()
    if not url.startswith("https://"):
        return
    head = "Erreur revenue" if reopened else ("Nouvelle erreur" if count == 1 else f"Erreur ×{count}")
    app = os.getenv("APP_URL", "Vasco")
    text = f"[Vasco] {head} ({source}) : {kind}: {message[:300]}\n{where}\n{app} · request {request_id or '-'}"
    try:
        # Discord reads "content", Slack and most others "text".
        httpx.post(url, json={"content": text[:1900], "text": text}, timeout=4)
    except httpx.HTTPError as e:
        log.warning("alert webhook failed: %s", type(e).__name__)


def list_errors(include_resolved: bool = False, limit: int = 100) -> List[Dict[str, Any]]:
    rows = db.query(
        "SELECT fingerprint, source, kind, message, location, stack, times_seen, first_seen, last_seen, "
        "last_request_id, release_tag, resolved FROM error_events "
        + ("" if include_resolved else "WHERE resolved=0 ")
        + "ORDER BY last_seen DESC LIMIT %s",
        (max(1, min(int(limit), 500)),),
    )
    return [{**r, "first_seen": db.to_ts(r["first_seen"]), "last_seen": db.to_ts(r["last_seen"]),
             "resolved": bool(r["resolved"])} for r in rows]


def resolve(fp: str) -> bool:
    return db.execute("UPDATE error_events SET resolved=1 WHERE fingerprint=%s", (fp,)) > 0


def summary(hours: int = 24) -> Dict[str, Any]:
    row = db.query_one(
        "SELECT COUNT(*) AS open_groups, COALESCE(SUM(times_seen), 0) AS occurrences FROM error_events "
        "WHERE resolved=0 AND last_seen > NOW() - INTERVAL %s HOUR", (int(hours),))
    return {"open_groups": int(row["open_groups"] or 0), "occurrences": int(row["occurrences"] or 0),
            "hours": hours} if row else {"open_groups": 0, "occurrences": 0, "hours": hours}


def purge() -> int:
    """Housekeeping: forgets errors not seen for RETENTION_DAYS and keeps at most MAX_ROWS groups."""
    n = db.execute("DELETE FROM error_events WHERE last_seen < NOW() - INTERVAL %s DAY", (RETENTION_DAYS,))
    row = db.query_one("SELECT COUNT(*) AS n FROM error_events")
    extra = int(row["n"] if row else 0) - MAX_ROWS
    if extra > 0:
        old = db.query("SELECT fingerprint FROM error_events ORDER BY last_seen ASC LIMIT %s", (extra,))
        for r in old:
            n += db.execute("DELETE FROM error_events WHERE fingerprint=%s", (r["fingerprint"],))
    return n
