"""Test setup: the API runs against a separate test database, never the real one.

MySQL (default): database VASCO_TEST_DB ("vasco_test") on 127.0.0.1 with the .env credentials;
in CI the MySQL service container.
PostgreSQL: set VASCO_TEST_DATABASE_URL=postgresql://user@host:port/vasco_test (CI runs both)."""
import os
import sys
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# Must happen before `backend` is imported: load_dotenv() never overrides variables already set
# (even set to ""), so these also mask whatever .env contains.
PG_TEST_URL = os.getenv("VASCO_TEST_DATABASE_URL", "").strip()
# VASCO_DATABASE_URL wins over DATABASE_URL in the app: blank it so a value in .env never reaches the tests.
os.environ["VASCO_DATABASE_URL"] = ""
if PG_TEST_URL:
    os.environ["DATABASE_URL"] = PG_TEST_URL
    os.environ["POSTGRES_URL"] = ""
    os.environ["MYSQL_HOST"] = ""
    os.environ["MYSQL_URL"] = ""
else:
    os.environ["MYSQL_DATABASE"] = os.getenv("VASCO_TEST_DB", "vasco_test")
    os.environ.setdefault("MYSQL_HOST", "127.0.0.1")  # forces MySQL even if .env has a PostgreSQL URL
    os.environ.pop("MYSQL_URL", None)
    for name in ("DATABASE_URL", "POSTGRES_URL"):
        os.environ[name] = ""

# Image tests choose their engine explicitly (a Gemini key in .env must not change which API they talk to).
os.environ["IMAGE_PROVIDER"] = "pollinations"

import socket  # noqa: E402

import pytest  # noqa: E402

from backend import db  # noqa: E402

# No test may reach the internet: results would depend on outside services (and could spend real quotas).
# Name lookups other than the local machine fail, and the test that tried is reported with the host name.
# VASCO_TEST_ALLOW_NETWORK=1 lifts this (e.g. to debug against a real API by hand).
_real_getaddrinfo = socket.getaddrinfo
_LOCAL_HOSTS = {"", "localhost", "127.0.0.1", "::1", "testserver"}
_network_attempts = []


def _no_network_getaddrinfo(host, *args, **kwargs):
    name = host.decode() if isinstance(host, bytes) else (host or "")
    if name not in _LOCAL_HOSTS and os.getenv("VASCO_TEST_ALLOW_NETWORK") != "1":
        _network_attempts.append(name)
        raise socket.gaierror(socket.EAI_NONAME, f"tests must not use the network (tried {name})")
    return _real_getaddrinfo(host, *args, **kwargs)


socket.getaddrinfo = _no_network_getaddrinfo


@pytest.fixture(autouse=True)
def _offline():
    _network_attempts.clear()
    yield
    assert not _network_attempts, f"this test tried to reach the internet: {sorted(set(_network_attempts))}"


def _db_available() -> bool:
    try:
        db.ensure_initialized()
        return True
    except Exception:
        return False


DB_OK = _db_available()
needs_db = pytest.mark.skipif(not DB_OK, reason="no MySQL server reachable for the test database")


@pytest.fixture(scope="session")
def client():
    if not DB_OK:
        pytest.skip("no MySQL server reachable for the test database")
    from fastapi.testclient import TestClient
    from backend.main import app

    with TestClient(app) as c:
        yield c


PASSWORD = "Vasco-test-Pw-2026"


@pytest.fixture(autouse=True)
def _fresh_state(request):
    """Every test starts with empty rate-limit counters and a cookie-less shared client."""
    if DB_OK:
        db.execute("DELETE FROM rate_limits")
        if "client" in request.fixturenames:
            request.getfixturevalue("client").cookies.clear()
    yield


def _register(client):
    """Registers a fresh user; API-style access with `Authorization: Bearer` (the browser uses the cookie)."""
    email = f"test.{uuid.uuid4().hex[:12]}@example.com"
    r = client.post("/api/auth/register", json={"name": "Test User", "email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    token = r.cookies.get("vasco_session")
    assert token and "token" not in r.json()
    client.cookies.clear()  # the shared client stays anonymous: each test says which user it is
    db.execute("DELETE FROM rate_limits")  # registering many test users from one "IP"
    return {"email": email, "token": token, "user": r.json()["user"],
            "headers": {"Authorization": f"Bearer {token}"}}


@pytest.fixture
def user(client):
    return _register(client)


@pytest.fixture
def other_user(client):
    return _register(client)
