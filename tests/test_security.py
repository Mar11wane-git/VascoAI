"""Security: sessions (cookie, hashing), passwords (policy, Argon2id), brute force and rate limits,
OAuth state and popup, CORS/CSRF, upload limits, SSRF, code execution, secrets."""
import hashlib
import socket
import uuid

import pytest
from fastapi.testclient import TestClient

from backend import db, security
from tests.conftest import PASSWORD, _register


def _email():
    return f"sec.{uuid.uuid4().hex[:12]}@example.com"


@pytest.fixture
def browser(client):
    """A separate client that keeps cookies, like a browser."""
    from backend.main import app
    with TestClient(app) as c:
        yield c


# ----------------------------- Session cookie -----------------------------
def test_browser_session_is_an_httponly_cookie(browser):
    r = browser.post("/api/auth/register", json={"name": "Cookie", "email": _email(), "password": PASSWORD})
    assert r.status_code == 200
    assert "token" not in r.json()
    set_cookie = r.headers["set-cookie"].lower()
    assert "vasco_session=" in set_cookie and "httponly" in set_cookie and "samesite=lax" in set_cookie
    assert browser.get("/api/profile").status_code == 200  # the cookie alone signs in
    assert browser.post("/api/auth/me").json()["user"]["name"] == "Cookie"
    browser.post("/api/auth/logout")
    assert browser.get("/api/profile").status_code == 401


def test_session_tokens_are_stored_hashed(client, user):
    stored = db.query("SELECT token FROM sessions WHERE user_id=%s", (user["user"]["id"],))
    assert [r["token"] for r in stored] == [security.hash_token(user["token"])]


def test_legacy_plain_token_is_upgraded(client, user):
    legacy = "legacy-" + uuid.uuid4().hex
    db.execute("INSERT INTO sessions (token, user_id, login_method) VALUES (%s,%s,'email')", (legacy, user["user"]["id"]))
    assert client.get("/api/profile", headers={"Authorization": f"Bearer {legacy}"}).status_code == 200
    assert not db.query_one("SELECT token FROM sessions WHERE token=%s", (legacy,))
    assert db.query_one("SELECT token FROM sessions WHERE token=%s", (security.hash_token(legacy),))


def test_old_local_storage_token_moves_into_the_cookie(browser, client, user):
    r = browser.post("/api/auth/me", json={"token": user["token"]})
    assert r.status_code == 200 and "httponly" in r.headers["set-cookie"].lower()
    assert browser.get("/api/profile").status_code == 200


# ----------------------------- Passwords -----------------------------
@pytest.mark.parametrize("password", ["short1", "password123", "12345678", "aaaaaaaaaa", "x" * 129])
def test_weak_passwords_are_refused(client, password):
    r = client.post("/api/auth/register", json={"name": "Weak", "email": _email(), "password": password})
    assert r.status_code == 400


def test_password_cannot_be_the_email(client):
    email = _email()
    r = client.post("/api/auth/register", json={"name": "Me", "email": email, "password": email.split("@")[0]})
    assert r.status_code == 400


def test_passwords_are_hashed_with_argon2id(client, user):
    row = db.query_one("SELECT password_hash, salt FROM users WHERE id=%s", (user["user"]["id"],))
    assert row["password_hash"].startswith("$argon2id$") and PASSWORD not in row["password_hash"]


def test_old_pbkdf2_hash_still_works_and_is_upgraded(client):
    email, uid, salt = _email(), "usr_" + uuid.uuid4().hex[:16], "abcdef0123456789"
    old = hashlib.pbkdf2_hmac("sha256", PASSWORD.encode(), salt.encode(), 100_000).hex()
    db.execute("INSERT INTO users (id, email, name, provider, salt, password_hash) VALUES (%s,%s,'Old','email',%s,%s)",
               (uid, email, salt, old))
    assert client.post("/api/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200
    assert db.query_one("SELECT password_hash FROM users WHERE id=%s", (uid,))["password_hash"].startswith("$argon2id$")


# ----------------------------- Brute force / rate limits -----------------------------
def test_unknown_email_and_wrong_password_look_the_same(client, user):
    a = client.post("/api/auth/login", json={"email": _email(), "password": PASSWORD})
    b = client.post("/api/auth/login", json={"email": user["email"], "password": "Wrong-password-1"})
    assert a.status_code == b.status_code == 400 and a.json() == b.json()


def test_account_locks_after_repeated_failures(client, user):
    for _ in range(8):
        client.post("/api/auth/login", json={"email": user["email"], "password": "Wrong-password-1"})
    r = client.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD})
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0


def test_registrations_per_ip_are_limited(client):
    codes = [client.post("/api/auth/register", json={"name": "R", "email": _email(), "password": PASSWORD}).status_code
             for _ in range(6)]
    assert codes[:5] == [200] * 5 and codes[5] == 429


def test_expensive_endpoints_have_a_per_user_budget(client, user):
    for _ in range(6):
        client.post("/api/profile/password", headers=user["headers"],
                    json={"current_password": "Wrong-password-1", "new_password": "Another-Pw-2026"})
    r = client.post("/api/profile/password", headers=user["headers"],
                    json={"current_password": PASSWORD, "new_password": "Another-Pw-2026"})
    assert r.status_code == 429


# ----------------------------- OAuth -----------------------------
@pytest.fixture
def google_configured(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-secret-value")
    from backend import auth
    monkeypatch.setattr(auth, "load_dotenv", lambda *a, **k: None)


STATE = "st_" + "a1" * 20


def test_oauth_login_binds_the_state_to_this_browser(browser, google_configured):
    r = browser.get(f"/api/auth/google/login?state={STATE}", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"].startswith("https://accounts.google.com/")
    assert "vasco_oauth_state=" in r.headers["set-cookie"] and "httponly" in r.headers["set-cookie"].lower()
    assert "Demande de connexion invalide" in browser.get("/api/auth/google/login?state=x").text


def test_oauth_callback_from_another_browser_is_refused(client, google_configured, monkeypatch):
    from backend import main
    called = []
    monkeypatch.setattr(main, "exchange_google_code_for_session", lambda **k: called.append(k))
    r = client.get(f"/api/auth/google/callback?code=abc&state={STATE}")  # no state cookie
    assert "expiré" in r.text and not called and "vasco_session" not in r.headers.get("set-cookie", "")


def test_oauth_success_sets_the_cookie_and_never_exposes_the_token(browser, google_configured, monkeypatch):
    from backend import main
    session = main.oauth_upsert_user(provider="google", email=_email(), name="Google User")

    async def fake_exchange(code, state):
        main.COMPLETED_OAUTH_STATES[state] = {"status": "completed"}
        return session

    monkeypatch.setattr(main, "exchange_google_code_for_session", fake_exchange)
    browser.get(f"/api/auth/google/login?state={STATE}", follow_redirects=False)
    r = browser.get(f"/api/auth/google/callback?code=abc&state={STATE}")
    assert session["token"] not in r.text
    assert "postMessage(data, window.location.origin)" in r.text and '"*"' not in r.text
    assert "oauth_token" not in r.text
    assert browser.get("/api/profile").status_code == 200  # signed in by the cookie the popup set
    status = browser.get(f"/api/auth/oauth/status?state={STATE}").json()
    assert status["status"] == "completed" and "token" not in status and "user" not in status


# ----------------------------- CORS / CSRF / headers -----------------------------
def test_cors_only_allows_known_origins(client):
    preflight = {"Access-Control-Request-Method": "POST"}
    evil = client.options("/api/auth/login", headers={"Origin": "https://evil.example", **preflight})
    assert evil.headers.get("access-control-allow-origin") is None
    ok = client.options("/api/auth/login", headers={"Origin": "http://localhost:5173", **preflight})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:5173"


def test_cookie_requests_from_another_site_are_refused(browser):
    browser.post("/api/auth/register", json={"name": "Csrf", "email": _email(), "password": PASSWORD})
    r = browser.put("/api/conversations/c1", json={"title": "x", "messages": [{"role": "user", "content": "hi"}]},
                    headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = browser.put("/api/conversations/c1", json={"title": "x", "messages": [{"role": "user", "content": "hi"}]},
                    headers={"Origin": "http://testserver"})
    assert r.status_code == 200


def test_security_headers(client):
    h = client.get("/api/models").headers
    assert h["x-content-type-options"] == "nosniff" and h["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in h["content-security-policy"]


def test_oversized_requests_are_refused(client, user, monkeypatch):
    from backend import main
    monkeypatch.setattr(main, "MAX_REQUEST_BYTES", 1000)
    r = client.put("/api/conversations/c2", headers=user["headers"],
                   json={"title": "x", "messages": [{"role": "user", "content": "a" * 5000}]})
    assert r.status_code == 413


def test_upload_limits(client, user, monkeypatch):
    from backend import main
    files = [("files", (f"f{i}.txt", b"hello", "text/plain")) for i in range(11)]
    assert client.post("/api/upload", headers=user["headers"], files=files).status_code == 400
    monkeypatch.setattr(main, "MAX_UPLOAD_FILE_BYTES", 1024)
    r = client.post("/api/upload", headers=user["headers"], files=[("files", ("big.txt", b"a" * 5000, "text/plain"))])
    assert r.status_code == 200 and r.json()["files"][0]["category"] == "error"


def test_voice_websocket_needs_the_session_cookie(client):
    from starlette.websockets import WebSocketDisconnect
    with client.websocket_connect("/api/voice/live") as ws:
        assert "Session" in ws.receive_json()["message"]
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/api/voice/live", headers={"Origin": "https://evil.example"}) as ws:
            ws.receive_json()


# ----------------------------- SSRF -----------------------------
@pytest.mark.parametrize("addr", ["127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254",
                                  "100.64.0.1", "0.0.0.0", "::1", "fe80::1", "fd00::1", "::ffff:10.0.0.1",
                                  "2002:a00:1::", "192.0.2.10"])
def test_internal_addresses_are_not_public(addr):
    from backend.agent.tools import _public_ip
    assert _public_ip(addr) is None


@pytest.mark.parametrize("url", ["http://localhost/", "http://127.0.0.1:8000/admin", "file:///etc/passwd",
                                 "http://user:pw@example.com/", "http://example.com:6379/", "gopher://example.com/"])
def test_fetch_url_refuses_internal_or_odd_urls(url):
    import asyncio
    from backend.agent.tools import tool_fetch_url
    out = asyncio.run(tool_fetch_url({"url": url}))
    assert not out.ok and "Refused" in out.content


def test_fetch_url_refuses_a_name_that_resolves_to_a_private_address(monkeypatch):
    import asyncio
    from backend.agent import tools
    monkeypatch.setattr(tools.socket, "getaddrinfo",
                        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.7", 0))])
    out = asyncio.run(tools.tool_fetch_url({"url": "http://rebind.example.com/"}))
    assert not out.ok and "not a public" in out.content


# ----------------------------- Code execution -----------------------------
def test_python_execution_cannot_be_enabled_on_a_public_server(monkeypatch):
    import asyncio
    from backend.agent import tools
    monkeypatch.setenv("AGENT_CODE_EXECUTION", "true")
    monkeypatch.setenv("VERCEL", "1")
    assert not tools.code_execution_enabled()
    assert "run_python" not in [t.name for t in tools.available_tools()]
    allowed = [t.name for t in tools.available_tools()]
    out = asyncio.run(tools.execute_tool("run_python", {"code": "print(1)"}, allowed))
    assert not out.ok
    monkeypatch.delenv("VERCEL")
    monkeypatch.setenv("APP_URL", "https://vasco.example.com")
    assert not tools.code_execution_enabled()


# ----------------------------- Secrets -----------------------------
def test_public_key_status_shows_no_key_characters(client, monkeypatch):
    from backend import ai_providers
    monkeypatch.setattr(ai_providers, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-testkey-ABCDEFGHIJKLMNOP")
    body = client.get("/api/models").text
    assert "sk-t" not in body and "MNOP" not in body
    assert client.get("/api/models").json()["keys_status"]["OPENAI_API_KEY"]["configured"] is True


def test_redact_removes_secrets(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestSecretValue123456")
    msg = "GET https://x.googleapis.com/v1?key=AIzaTestSecretValue123456&alt=sse failed; Bearer abcdefghijklmnop"
    out = security.redact(msg)
    assert "AIzaTestSecretValue123456" not in out and "abcdefghijklmnop" not in out and "alt=sse" in out


def test_no_third_party_oauth_credentials_in_the_code():
    from backend import auth
    assert not hasattr(auth, "DEFAULT_GOOGLE_CLIENT_SECRET") and not hasattr(auth, "DEFAULT_GITHUB_DEVICE_CLIENT_ID")
