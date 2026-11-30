"""Simulated third-party HTTP APIs for the tests (no network)."""
import json
from typing import Callable, Dict, List, Tuple

import httpx


class RouterAPI:
    """Answers by "METHOD host/path" (query ignored); records every request. Unknown routes fail the test."""

    def __init__(self, routes: Dict[str, object] = None):
        self.routes: Dict[str, object] = dict(routes or {})
        self.requests: List[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = f"{request.method} {request.url.host}{request.url.path}"
        if key not in self.routes:
            raise AssertionError(f"unexpected request: {key}")
        r = self.routes[key]
        if isinstance(r, list):  # successive answers
            r = r.pop(0) if len(r) > 1 else r[0]
        return r(request) if callable(r) else r

    def form(self, i: int = -1) -> Dict[str, str]:
        return dict(httpx.QueryParams(self.requests[i].content.decode()))

    def hits(self, path: str) -> int:
        return sum(1 for r in self.requests if r.url.path == path)


_REAL_ASYNC_CLIENT = httpx.AsyncClient  # captured before any test replaces it


def mock_httpx(monkeypatch, handler: Callable[[httpx.Request], httpx.Response]) -> None:
    """Every httpx.AsyncClient created from now on (in this test) sends its requests to `handler`.
    Calling it again in the same test switches to the new handler."""

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)


def json_response(data, status: int = 200, headers: Dict[str, str] = None) -> httpx.Response:
    return httpx.Response(status, content=json.dumps(data).encode(),
                          headers={"content-type": "application/json", **(headers or {})})
