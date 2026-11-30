"""
Logging and monitoring.

- Structured logs: one JSON object per line on stdout (Vercel, Docker and most hosts collect stdout),
  secrets removed by security.redact().
- Every API request gets an id (X-Request-ID header, echoed back) and one access-log line with its
  status and duration. Query strings are never logged (they can carry OAuth codes or states).
- Agent runs log one "agent_run" line each (see agent/runner.py) and are kept in the agent_runs table
  for /api/admin/stats.
- Unhandled exceptions are also grouped in the error_events table (see monitoring.py).
"""
import asyncio
import json
import logging
import os
import re
import sys
import time
import uuid
from typing import Any

from starlette.datastructures import MutableHeaders

from backend.security import redact

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{8,64}$")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            data.update(fields)
        if record.exc_info:
            data["exc"] = self.formatException(record.exc_info)[-3000:]
        return redact(json.dumps(data, ensure_ascii=False, default=str))


_configured = False


def setup_logging() -> None:
    """JSON lines for the app's own loggers ("vasco.*"); uvicorn keeps its usual output."""
    global _configured
    if _configured:
        return
    _configured = True
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("vasco")
    logger.handlers[:] = [handler]
    logger.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
    logger.propagate = False


def log_event(event: str, level: int = logging.INFO, **fields: Any) -> None:
    logging.getLogger("vasco.events").log(level, event, extra={"fields": {"event": event, **fields}})


class RequestLogMiddleware:
    """Pure ASGI: request id + one access-log line per /api request (duration includes streamed bodies)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/api/"):
            return await self.app(scope, receive, send)
        incoming = dict(scope.get("headers") or []).get(b"x-request-id", b"").decode("latin-1")
        request_id = incoming if _REQUEST_ID_RE.match(incoming) else uuid.uuid4().hex[:16]
        scope.setdefault("state", {})["request_id"] = request_id
        started = time.perf_counter()
        status = {"code": 500}

        async def send_logged(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                _access_log(scope, request_id, status["code"], started)
            await send(message)

        try:
            await self.app(scope, receive, send_logged)
        except Exception as exc:
            _access_log(scope, request_id, 500, started)
            from backend import monitoring  # here: monitoring needs the database layer, loaded after this module
            await asyncio.to_thread(monitoring.capture_exception, exc, where=scope.get("path", ""),
                                    request_id=request_id)
            raise


def _access_log(scope, request_id: str, status: int, started: float) -> None:
    level = logging.WARNING if status >= 500 else logging.INFO
    logging.getLogger("vasco.http").log(level, "request", extra={"fields": {
        "event": "request", "request_id": request_id, "method": scope.get("method"),
        "path": scope.get("path"), "status": status,
        "duration_ms": int((time.perf_counter() - started) * 1000),
    }})
