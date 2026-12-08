"""Security rules checked over the whole API rather than one endpoint at a time:
- every route needs a session unless it is on the public list (a new route can't be forgotten);
- a user can never read, change or delete another user's data (ids from another account give 404);
- hostile input (injection-shaped ids, odd types, path traversal) is refused cleanly, never a 500;
- error responses carry no secrets or internals, and always the security headers."""
import re
import uuid

import pytest
from fastapi.routing import APIRoute

from backend import db
from tests.conftest import needs_db

pytestmark = needs_db

# Routes that answer without a session, and why.
PUBLIC = {
    ("GET", "/"), ("GET", "/favicon.ico"),                     # the web page itself
    ("GET", "/api/health"),                                    # uptime monitors
    ("GET", "/api/models"), ("GET", "/api/agent/tools"),       # catalogue shown on the sign-in screen
    ("GET", "/api/voice/config"), ("GET", "/api/videos/config"), ("GET", "/api/upload/config"),
    ("GET", "/api/image"),                                     # signed links (the signature is the check)
    ("POST", "/api/errors"),                                   # crash reports, also from the sign-in screen
    ("POST", "/api/auth/register"), ("POST", "/api/auth/login"), ("POST", "/api/auth/logout"),
    ("POST", "/api/auth/me"), ("GET", "/api/auth/oauth/status"),
    ("GET", "/api/auth/google/login"), ("GET", "/api/auth/google/callback"),
    ("GET", "/api/auth/github/login"), ("GET", "/api/auth/github/callback"),
    ("POST", "/api/auth/github/device/start"), ("POST", "/api/auth/github/device/poll"),
    ("GET", "/sw.js"), ("GET", "/manifest.webmanifest"),       # PWA files the browser fetches without a session
    ("POST", "/api/pwa/beta"),                                 # tester invite link, opened before sign-in (signed, rate-limited)
}


def _routes():
    from backend.main import app
    for r in app.routes:
        if isinstance(r, APIRoute):
            for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
                yield m, r.path


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "0123456789abcdef", path)


def test_the_public_list_matches_real_routes():
    routes = set(_routes())
    assert PUBLIC <= routes, f"public routes that no longer exist: {PUBLIC - routes}"


@pytest.mark.parametrize("method,path", sorted(set(_routes()) - PUBLIC))
def test_every_other_route_needs_a_session(client, method, path):
    r = client.request(method, _concrete(path), json={})
    assert r.status_code == 401, f"{method} {path} answered {r.status_code} without a session"
    r = client.request(method, _concrete(path), json={}, headers={"Authorization": "Bearer forged-token-123"})
    assert r.status_code == 401, f"{method} {path} accepted a forged token"


# ----------------------------- one account vs another -----------------------------

def test_conversations_are_private(client, user, other_user):
    client.put("/api/conversations/conv_mine", headers=user["headers"],
               json={"title": "secret", "messages": [{"role": "user", "content": "mon secret"}]})
    theirs = client.get("/api/conversations", headers=other_user["headers"]).text
    assert "mon secret" not in theirs and "conv_mine" not in theirs
    client.delete("/api/conversations/conv_mine", headers=other_user["headers"])  # their own (empty) id
    assert "mon secret" in client.get("/api/conversations", headers=user["headers"]).text


def test_agent_runs_and_videos_belong_to_their_owner(client, user, other_user):
    from backend.agent import runs
    rid = uuid.uuid4().hex[:16]
    runs.create(rid, user["user"]["id"], "openai", "gpt")
    assert client.post(f"/api/agent/runs/{rid}/cancel", headers=other_user["headers"]).status_code == 404
    assert client.post(f"/api/agent/runs/{rid}/cancel", headers=user["headers"]).status_code == 200
    vid = uuid.uuid4().hex[:16]
    db.execute("INSERT INTO videos (id, user_id, object_key, status) VALUES (%s, %s, %s, 'ready')",
               (vid, user["user"]["id"], f"videos/{user['user']['id']}/{vid}.mp4"))
    assert client.delete(f"/api/videos/{vid}", headers=other_user["headers"]).status_code == 404
    assert client.post(f"/api/videos/{vid}/complete", headers=other_user["headers"]).status_code in (400, 404)
    assert db.query_one("SELECT id FROM videos WHERE id=%s", (vid,))
    usage = client.get("/api/profile/usage", headers=other_user["headers"]).json()
    assert rid not in str(usage)


def test_admin_endpoints_need_an_admin(client, user, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "boss@example.com")
    for method, path in [("GET", "/api/admin/stats"), ("GET", "/api/admin/errors"),
                         ("POST", "/api/admin/errors/" + "a" * 40 + "/resolve")]:
        assert client.request(method, path, headers=user["headers"]).status_code == 403, path
    assert client.post("/api/settings/keys", headers=user["headers"], json={"OPENAI_API_KEY": "sk-x"}).status_code == 403


# ----------------------------- hostile input -----------------------------

@pytest.mark.parametrize("conv_id", ["x' OR '1'='1", "../../etc/passwd", "a" * 65, "id;DROP TABLE users", "%00"])
def test_injection_shaped_conversation_ids_are_refused(client, user, conv_id):
    from urllib.parse import quote
    r = client.put(f"/api/conversations/{quote(conv_id, safe='')}", headers=user["headers"],
                   json={"title": "t", "messages": []})
    assert r.status_code in (400, 404, 422)
    assert db.query_one("SELECT COUNT(*) AS n FROM users")["n"] > 0


@pytest.mark.parametrize("params", ["since=abc", "since=-5", "since=1e999", "since=99999999999999999999999"])
def test_odd_query_values_never_crash(client, user, params):
    r = client.get(f"/api/conversations?{params}", headers=user["headers"])
    assert r.status_code in (200, 422)


@pytest.mark.parametrize("body", [{"messages": "not a list"}, {"messages": [{"role": 1}]}, [], "texte"])
def test_malformed_bodies_get_422_not_500(client, user, body):
    r = client.post("/api/agent/stream", headers=user["headers"], json=body)
    assert r.status_code == 422


@pytest.mark.parametrize("path", ["/static/../backend/main.py", "/static/..%2f..%2f.env", "/static/%2e%2e/.env"])
def test_static_files_cannot_escape_their_folder(client, path):
    r = client.get(path)
    assert r.status_code in (400, 404) and "MYSQL" not in r.text and "import" not in r.text


def test_oauth_error_page_escapes_what_it_shows(client):
    r = client.get('/api/auth/google/callback?error=<script>alert(1)</script>&state=' + "s" * 20)
    assert "<script>alert(1)" not in r.text and "&lt;script&gt;" in r.text


def test_signed_image_links_cannot_be_altered(client):
    from backend.images import image_url
    url = image_url("a cat", 512, 512, 7)
    assert "sig=" in url
    altered = url.replace("a+cat", "a+dog").replace("a%20cat", "a%20dog")
    assert client.get(altered).status_code == 403
    assert client.get(url.replace("w=512", "w=1536")).status_code == 403


# ----------------------------- what errors reveal -----------------------------

def test_errors_carry_no_secrets_and_keep_the_headers(client, user, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-SECRETSECRETSECRETSECRET123")
    for r in (client.get("/api/does-not-exist"),
              client.post("/api/auth/login", json={"email": "x@example.com", "password": "nope"}),
              client.post("/api/agent/stream", headers=user["headers"], json={"messages": "x"})):
        assert "SECRETSECRET" not in r.text and "Traceback" not in r.text
        assert r.headers.get("x-content-type-options") == "nosniff"
        assert r.headers.get("x-frame-options") == "DENY"


def test_login_does_not_reveal_which_emails_exist(client, user):
    a = client.post("/api/auth/login", json={"email": user["email"], "password": "Wrong-Pw-2026!"})
    db.execute("DELETE FROM rate_limits")
    b = client.post("/api/auth/login", json={"email": "nobody." + uuid.uuid4().hex + "@example.com",
                                              "password": "Wrong-Pw-2026!"})
    assert a.status_code == b.status_code and a.json() == b.json()
