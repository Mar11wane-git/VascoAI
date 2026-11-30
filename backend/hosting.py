"""
Limits of the host the app runs on, in one place.

On Vercel a function is stopped after its max duration (300 s on the Hobby plan, set in vercel.json) and
request/response bodies are capped at 4.5 MB (streamed responses excepted). Every timeout in the app is kept
under the first, so a slow request ends with a clean JSON error instead of the host cutting it off, and the
browser is told the second so it never sends a body the host would refuse.
"""
import os

ON_VERCEL = bool(os.getenv("VERCEL"))


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


# Seconds a request may run on this host (0 = no limit, e.g. uvicorn on your own machine or Docker).
FUNCTION_MAX_S = _env_int("FUNCTION_MAX_DURATION_S", 300 if ON_VERCEL else 0)

# Largest request body the host lets through (None = only the app's own limits apply).
REQUEST_BODY_LIMIT = _env_int("HOST_REQUEST_BODY_LIMIT", 4_500_000 if ON_VERCEL else 0) or None


def cap(seconds: float, margin: float = 20) -> float:
    """`seconds`, shortened so that it ends `margin` seconds before the host stops the function."""
    if FUNCTION_MAX_S:
        return max(5.0, min(float(seconds), FUNCTION_MAX_S - margin))
    return float(seconds)


# Every non-streamed API request ends within this (a JSON 504 instead of the host's own error page).
REQUEST_TIMEOUT_S = cap(_env_int("REQUEST_TIMEOUT_S", 600), margin=15)
