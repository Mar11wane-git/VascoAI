"""Which PostgreSQL URL the app uses. VASCO_DATABASE_URL wins over the URLs a hosting integration manages
(DATABASE_URL / POSTGRES_URL), so one environment (e.g. Vercel Preview) can use its own database without
touching the integration that production relies on."""
import pytest

from backend import db, security

PREVIEW = "postgresql://preview_user:preview-pass-123@preview-host.example/vasco_preview?sslmode=require"
PROD = "postgresql://prod_user:prod-pass-456@prod-host.example/neondb?sslmode=require"


@pytest.fixture
def pg_env(monkeypatch):
    for name in ("MYSQL_URL", "MYSQL_HOST", "VASCO_DATABASE_URL", "DATABASE_URL", "POSTGRES_URL"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_vasco_database_url_wins_over_integration_urls(pg_env):
    pg_env.setenv("DATABASE_URL", PROD)
    pg_env.setenv("POSTGRES_URL", PROD)
    pg_env.setenv("VASCO_DATABASE_URL", PREVIEW)
    assert db._pg_url() == PREVIEW
    assert "vasco_preview" in db.describe() and "preview-pass" not in db.describe()


def test_without_override_nothing_changes(pg_env):
    pg_env.setenv("DATABASE_URL", PROD)
    assert db._pg_url() == PROD
    pg_env.setenv("VASCO_DATABASE_URL", "   ")  # blank: ignored
    assert db._pg_url() == PROD


def test_override_is_ignored_when_mysql_is_configured(pg_env):
    pg_env.setenv("MYSQL_HOST", "127.0.0.1")
    pg_env.setenv("VASCO_DATABASE_URL", PREVIEW)
    assert db._pg_url() == ""


def test_override_is_redacted_from_logs(pg_env):
    pg_env.setenv("VASCO_DATABASE_URL", PREVIEW)
    assert PREVIEW not in security.redact(f"connect failed: {PREVIEW}")


def test_test_suite_masks_the_override():
    """conftest must blank VASCO_DATABASE_URL (as it does DATABASE_URL), or a value in a developer's .env would
    point the test suite, which empties tables, at that real database instead of the test one."""
    import os
    assert os.environ.get("VASCO_DATABASE_URL") == ""
