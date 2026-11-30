"""Keys edited in .env are picked up without a restart, but never override what the host itself set."""
from backend import settings


def test_env_file_updates_but_never_overrides_the_host(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    monkeypatch.setattr(settings, "ENV_PATH", str(env))
    monkeypatch.setattr(settings, "_applied_from_file", {})
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://host-set:11500")   # set by the host / a test
    monkeypatch.setenv("OPENAI_API_KEY", "from-file-1")              # loaded from .env at startup

    env.write_text("GEMINI_API_KEY=g1\nOLLAMA_BASE_URL=http://localhost:11434\nOPENAI_API_KEY=from-file-1\n"
                   "MYSQL_HOST=elsewhere\n")
    settings.reload_env()
    import os
    assert os.environ["GEMINI_API_KEY"] == "g1"                       # new key: picked up
    assert os.environ["OLLAMA_BASE_URL"] == "http://host-set:11500"   # host value kept
    assert os.environ.get("MYSQL_HOST") != "elsewhere"                # not reloadable at runtime

    env.write_text("GEMINI_API_KEY=g2\nOPENAI_API_KEY=from-file-2\n")  # the user edits .env
    settings.reload_env()
    assert os.environ["GEMINI_API_KEY"] == "g2" and os.environ["OPENAI_API_KEY"] == "from-file-2"

    os.environ["GEMINI_API_KEY"] = "saved-from-ui"                    # the app writes a key itself
    settings.remember_file_value("GEMINI_API_KEY", "saved-from-ui")
    env.write_text("GEMINI_API_KEY=g3\n")
    settings.reload_env()
    assert os.environ["GEMINI_API_KEY"] == "g3"
