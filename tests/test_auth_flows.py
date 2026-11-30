"""Authentication end to end: Google and GitHub OAuth against simulated provider APIs, GitHub's device
flow, session lifetime, password change, session management, account deletion and profile rules."""
import base64
import io
import uuid

import pytest
from fastapi.testclient import TestClient

from backend import db
from tests.conftest import PASSWORD, needs_db
from tests.fakes import RouterAPI, json_response, mock_httpx

pytestmark = needs_db

STATE = "st_" + "b2" * 20


def _email():
    return f"flow.{uuid.uuid4().hex[:12]}@example.com"


@pytest.fixture
def browser(client):
    from backend.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture
def oauth_apps(monkeypatch):
    from backend import auth
    for k, v in {"GOOGLE_CLIENT_ID": "test-client.apps.googleusercontent.com", "GOOGLE_CLIENT_SECRET": "g-secret",
                 "GITHUB_CLIENT_ID": "Iv1.testclient", "GITHUB_CLIENT_SECRET": "gh-secret"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(auth, "reload_env", lambda: None)


def _register(c, email=None, password=PASSWORD):
    r = c.post("/api/auth/register", json={"name": "Flow User", "email": email or _email(), "password": password})
    assert r.status_code == 200, r.text
    db.execute("DELETE FROM rate_limits")
    return r


def _google_sign_in(browser, monkeypatch, profile, token_status=200):
    api = RouterAPI({
        "POST oauth2.googleapis.com/token": json_response(
            {"access_token": "ya29.test", "id_token": "x.y.z"} if token_status == 200 else {"error": "invalid_grant"},
            token_status),
        "GET www.googleapis.com/oauth2/v3/userinfo": json_response(profile),
    })
    mock_httpx(monkeypatch, api.handler)
    browser.get(f"/api/auth/google/login?state={STATE}", follow_redirects=False)
    return api, browser.get(f"/api/auth/google/callback?code=4/test-code&state={STATE}")


# ----------------------------- Google -----------------------------

def test_google_sign_in_creates_the_account_and_sets_the_cookie(browser, oauth_apps, monkeypatch):
    email = _email()
    api, r = _google_sign_in(browser, monkeypatch, {"sub": "1234", "email": email, "email_verified": True,
                                                    "name": "Amine G", "picture": "https://lh3.example/p.jpg"})
    assert r.status_code == 200 and "VASCO_OAUTH_SUCCESS" in r.text
    sent = api.form(0)
    assert sent["code"] == "4/test-code" and sent["client_secret"] == "g-secret"
    assert sent["grant_type"] == "authorization_code"
    assert "g-secret" not in r.text and "ya29.test" not in r.text
    me = browser.get("/api/profile").json()
    assert me["user"]["email"] == email and me["user"]["provider"] == "google"
    assert browser.get(f"/api/auth/oauth/status?state={STATE}").json()["status"] == "completed"


def test_google_unverified_email_is_refused(browser, oauth_apps, monkeypatch):
    email = _email()
    _, r = _google_sign_in(browser, monkeypatch, {"sub": "9", "email": email, "email_verified": False, "name": "X"})
    assert "VASCO_OAUTH_ERROR" in r.text and "vérifiée" in r.text
    assert browser.get("/api/profile").status_code == 401
    assert not db.query_one("SELECT id FROM users WHERE email=%s", (email,))


def test_google_refusal_shows_an_error_without_details(browser, oauth_apps, monkeypatch):
    _, r = _google_sign_in(browser, monkeypatch, {}, token_status=400)
    assert "VASCO_OAUTH_ERROR" in r.text and "refusée (400)" in r.text
    assert "invalid_grant" not in r.text and "g-secret" not in r.text


def test_google_sign_in_joins_the_existing_email_account(browser, client, oauth_apps, monkeypatch):
    email = _email()
    first = _register(client, email).json()["user"]
    client.cookies.clear()
    _, r = _google_sign_in(browser, monkeypatch, {"sub": "77", "email": email.upper(), "email_verified": True,
                                                  "name": "Same Person"})
    assert "VASCO_OAUTH_SUCCESS" in r.text
    assert browser.get("/api/profile").json()["user"]["id"] == first["id"]
    assert db.query_one("SELECT COUNT(*) AS n FROM users WHERE email=%s", (email,))["n"] == 1


# ----------------------------- GitHub -----------------------------

def _github(monkeypatch, user, emails, token="gho_test"):
    api = RouterAPI({
        "POST github.com/login/oauth/access_token": json_response({"access_token": token} if token else
                                                                  {"error": "bad_verification_code",
                                                                   "error_description": "The code is wrong."}),
        "GET api.github.com/user": json_response(user),
        "GET api.github.com/user/emails": json_response(emails),
    })
    mock_httpx(monkeypatch, api.handler)
    return api


def test_github_web_sign_in_uses_the_verified_primary_email(browser, oauth_apps, monkeypatch):
    verified = _email()
    api = _github(monkeypatch, {"id": 4242, "login": "amine-dev", "name": None, "email": None,
                                "avatar_url": "https://avatars.example/u/4242"},
                  [{"email": "other@example.com", "primary": False, "verified": True},
                   {"email": verified, "primary": True, "verified": True}])
    browser.get(f"/api/auth/github/login?state={STATE}", follow_redirects=False)
    r = browser.get(f"/api/auth/github/callback?code=ghcode&state={STATE}")
    assert "VASCO_OAUTH_SUCCESS" in r.text
    user = browser.get("/api/profile").json()["user"]
    assert user["email"] == verified and user["username"] == "amine-dev"
    assert api.requests[1].headers["authorization"] == "Bearer gho_test"


def test_github_never_trusts_an_unverified_email(browser, client, oauth_apps, monkeypatch):
    """Someone could add a victim's address, unverified, to their GitHub account: it must not open the
    victim's Vasco account."""
    victim = _email()
    victim_id = _register(client, victim).json()["user"]["id"]
    client.cookies.clear()
    _github(monkeypatch, {"id": 666, "login": "attacker", "email": None},
            [{"email": victim, "primary": True, "verified": False}])
    browser.get(f"/api/auth/github/login?state={STATE}", follow_redirects=False)
    browser.get(f"/api/auth/github/callback?code=x&state={STATE}")
    user = browser.get("/api/profile").json()["user"]
    assert user["id"] != victim_id and user["email"] == "attacker@users.noreply.github.com"


def test_github_bad_code_is_reported(browser, oauth_apps, monkeypatch):
    _github(monkeypatch, {}, [], token=None)
    browser.get(f"/api/auth/github/login?state={STATE}", follow_redirects=False)
    r = browser.get(f"/api/auth/github/callback?code=x&state={STATE}")
    assert "VASCO_OAUTH_ERROR" in r.text and "The code is wrong." in r.text


def test_github_device_flow(browser, monkeypatch):
    from backend import auth
    monkeypatch.setenv("GITHUB_CLIENT_ID", "Iv1.deviceonly")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "")  # no web redirect: device flow
    monkeypatch.setattr(auth, "reload_env", lambda: None)
    email = _email()
    api = RouterAPI({
        "POST github.com/login/device/code": json_response({"device_code": "dc_1", "user_code": "ABCD-1234",
                                                            "verification_uri": "https://github.com/login/device",
                                                            "expires_in": 900, "interval": 5}),
        "POST github.com/login/oauth/access_token": [json_response({"error": "authorization_pending"}),
                                                     json_response({"access_token": "gho_dev"})],
        "GET api.github.com/user": json_response({"id": 5, "login": "dev", "email": email}),
    })
    mock_httpx(monkeypatch, api.handler)
    start = browser.post("/api/auth/github/device/start").json()
    assert start["mode"] == "device_flow" and start["user_code"] == "ABCD-1234"
    assert browser.post("/api/auth/github/device/poll", json={"device_code": "dc_1"}).json()["status"] == "pending"
    done = browser.post("/api/auth/github/device/poll", json={"device_code": "dc_1"})
    assert done.json()["status"] == "completed" and "token" not in done.json()
    assert "gho_dev" not in done.text
    assert browser.get("/api/profile").json()["user"]["email"] == email


# ----------------------------- sessions and passwords -----------------------------

def test_idle_session_expires(client, user):
    from backend.auth import SESSION_MAX_IDLE_DAYS, hash_token
    assert client.get("/api/profile", headers=user["headers"]).status_code == 200
    db.execute("UPDATE sessions SET last_seen_at = NOW() - INTERVAL %s DAY WHERE token=%s",
               (SESSION_MAX_IDLE_DAYS + 1, hash_token(user["token"])))
    assert client.get("/api/profile", headers=user["headers"]).status_code == 401


def test_password_change_closes_the_other_sessions(client, user):
    other = client.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD})
    other_headers = {"Authorization": f"Bearer {other.cookies.get('vasco_session')}"}
    client.cookies.clear()
    new = "Vasco-New-Pw-2027!"
    assert client.post("/api/profile/password", headers=user["headers"],
                       json={"current_password": "wrong", "new_password": new}).status_code == 400
    assert client.post("/api/profile/password", headers=user["headers"],
                       json={"current_password": PASSWORD, "new_password": PASSWORD}).status_code == 400
    r = client.post("/api/profile/password", headers=user["headers"],
                    json={"current_password": PASSWORD, "new_password": new})
    assert r.status_code == 200 and r.json()["sessions_closed"] >= 1
    assert client.get("/api/profile", headers=user["headers"]).status_code == 200   # this device stays in
    assert client.get("/api/profile", headers=other_headers).status_code == 401     # the other one is out
    db.execute("DELETE FROM rate_limits")
    assert client.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD}).status_code == 400
    assert client.post("/api/auth/login", json={"email": user["email"], "password": new}).status_code == 200


def test_sessions_can_be_listed_and_revoked(client, user):
    other = client.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD})
    other_headers = {"Authorization": f"Bearer {other.cookies.get('vasco_session')}"}
    client.cookies.clear()
    sessions = client.get("/api/profile/sessions", headers=user["headers"]).json()["sessions"]
    assert len(sessions) == 2 and sum(1 for s in sessions if s["current"]) == 1
    assert all(user["token"] not in str(s) for s in sessions)  # ids, never tokens
    current = next(s for s in sessions if s["current"])
    other_one = next(s for s in sessions if not s["current"])
    assert client.delete(f"/api/profile/sessions/{current['id']}", headers=user["headers"]).status_code == 400
    assert client.delete(f"/api/profile/sessions/{other_one['id']}", headers=user["headers"]).status_code == 200
    assert client.get("/api/profile", headers=other_headers).status_code == 401


def test_a_user_cannot_revoke_someone_elses_session(client, user, other_user):
    theirs = client.get("/api/profile/sessions", headers=other_user["headers"]).json()["sessions"][0]
    assert client.delete(f"/api/profile/sessions/{theirs['id']}", headers=user["headers"]).status_code == 404
    assert client.get("/api/profile", headers=other_user["headers"]).status_code == 200


def test_account_deletion_removes_everything(client, user):
    uid = user["user"]["id"]
    client.put("/api/conversations/conv_del", headers=user["headers"],
               json={"title": "t", "messages": [{"role": "user", "content": "x"}]})
    bad = client.post("/api/profile/delete", headers=user["headers"], json={"password": "faux", "confirm": ""})
    assert bad.status_code == 400 and "Mot de passe" in bad.json()["detail"]
    ok = client.post("/api/profile/delete", headers=user["headers"], json={"password": PASSWORD, "confirm": ""})
    assert ok.status_code == 200
    assert client.get("/api/profile", headers=user["headers"]).status_code == 401
    for table in ("users", "sessions", "conversations", "user_profiles"):
        col = "id" if table == "users" else "user_id"
        assert db.query_one(f"SELECT COUNT(*) AS n FROM {table} WHERE {col}=%s", (uid,))["n"] == 0, table


def test_account_without_password_confirms_deletion_by_typing(client):
    from backend.auth import oauth_upsert_user
    session = oauth_upsert_user(provider="google", email=_email(), name="OAuth Only")
    h = {"Authorization": f"Bearer {session['token']}"}
    bad = client.post("/api/profile/delete", headers=h, json={"password": "", "confirm": "oui"})
    assert bad.status_code == 400 and "SUPPRIMER" in bad.json()["detail"]
    assert client.post("/api/profile/delete", headers=h, json={"confirm": "supprimer"}).status_code == 200
    assert client.get("/api/profile", headers=h).status_code == 401


# ----------------------------- profile rules -----------------------------

def test_profile_update_and_validation(client, user, other_user):
    h = user["headers"]
    ok = client.put("/api/profile", headers=h, json={"username": "amine_" + uuid.uuid4().hex[:6], "city": "Fès",
                                                     "interests": ["IA", "darija"], "birth_date": "2001-05-04",
                                                     "bio": "<script>alert(1)</script>"})
    assert ok.status_code == 200, ok.text
    prof = client.get("/api/profile", headers=h).json()
    assert prof["profile"]["city"] == "Fès" and prof["profile"]["interests"] == ["IA", "darija"]
    taken = prof["user"]["username"]
    assert client.put("/api/profile", headers=other_user["headers"], json={"username": taken}).status_code == 400
    for bad in ({"birth_date": "04/05/2001"}, {"birth_date": "1800-01-01"}, {"phone": "call me maybe"},
                {"name": "A"}, {"username": "a b"}, {"pref_theme": "rainbow"}):
        assert client.put("/api/profile", headers=h, json=bad).status_code == 400, bad


def _png(size=(8, 8)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def test_avatar_rules(client, user):
    h = user["headers"]
    assert client.post("/api/profile/avatar", headers=h, json={"data_url": _png()}).status_code == 200
    assert client.get("/api/profile", headers=h).json()["user"]["avatar"].startswith("data:image/png")
    svg = "data:image/svg+xml;base64," + base64.b64encode(b"<svg onload=alert(1)>").decode()
    assert client.post("/api/profile/avatar", headers=h, json={"data_url": svg}).status_code == 400
    fake = "data:image/png;base64," + base64.b64encode(b"not an image").decode()
    assert client.post("/api/profile/avatar", headers=h, json={"data_url": fake}).status_code == 400
    big = "data:image/png;base64," + base64.b64encode(b"\x89PNG" + b"0" * 700_000).decode()
    assert client.post("/api/profile/avatar", headers=h, json={"data_url": big}).status_code == 400
