"""Picking up provider keys edited in .env without restarting the server."""
import os

from dotenv import dotenv_values

ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")

# Only these are re-read at runtime. Database, security and deployment settings are read once at startup:
# re-reading them could switch databases under a running server (and would override the host's or the
# tests' environment).
RELOADABLE = {
    "GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "OPENROUTER_API_KEY",
    "POLLINATIONS_API_KEY", "POLLINATIONS_TEXT_MODEL", "POLLINATIONS_IMAGE_MODEL", "OLLAMA_BASE_URL",
    "VASCO_LLM_URL", "VASCO_LLM_MODEL", "VASCO_LLM_KEY",
    "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET",
}


# Value each key had in .env when last applied. A key whose current value is something else was set by the
# process environment itself (the host, a container, a test): .env never overrides that.
_applied_from_file: dict = {}


def remember_file_value(key: str, value: str) -> None:
    """Called after the app itself writes a key to .env."""
    _applied_from_file[key] = value


def reload_env() -> None:
    if not os.path.exists(ENV_PATH):
        return
    for key, value in dotenv_values(ENV_PATH).items():
        if key not in RELOADABLE or value is None:
            continue
        current = os.environ.get(key)
        came_from_file = current is None or current == _applied_from_file.get(key, value)
        if came_from_file:
            os.environ[key] = value
            _applied_from_file[key] = value
