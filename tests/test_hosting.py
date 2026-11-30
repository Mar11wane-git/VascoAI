"""Phase 6: serverless limits (body sizes, deadlines), large files, cold-start paths and error monitoring."""
import asyncio
import base64
import io
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import db, file_processor, hosting, migrations, monitoring
from tests.conftest import needs_db

pytestmark = needs_db


# ----------------------------- hosting limits -----------------------------

def test_cap_keeps_timeouts_under_the_host_limit(monkeypatch):
    monkeypatch.setattr(hosting, "FUNCTION_MAX_S", 300)
    assert hosting.cap(240, margin=30) == 240
    assert hosting.cap(400, margin=30) == 270
    monkeypatch.setattr(hosting, "FUNCTION_MAX_S", 0)  # own server: no host limit
    assert hosting.cap(400, margin=30) == 400


def test_deadline_middleware_answers_json_504():
    from backend.main import DeadlineMiddleware

    inner = FastAPI()

    @inner.get("/api/slow")
    async def slow():
        await asyncio.sleep(2)
        return {"ok": True}

    @inner.get("/api/fast")
    async def fast():
        return {"ok": True}

    inner.add_middleware(DeadlineMiddleware, seconds=0.2)
    with TestClient(inner) as c:
        t = time.perf_counter()
        r = c.get("/api/slow")
        assert r.status_code == 504 and "trop de temps" in r.json()["detail"]
        assert time.perf_counter() - t < 1.5
        assert c.get("/api/fast").json() == {"ok": True}


def test_upload_config_respects_the_host_body_limit(client, monkeypatch):
    own = client.get("/api/upload/config").json()
    assert own["max_file_bytes"] == 15 * 1024 * 1024
    monkeypatch.setattr(hosting, "REQUEST_BODY_LIMIT", 4_500_000)
    vercel = client.get("/api/upload/config").json()
    assert vercel["max_file_bytes"] < 4_500_000 and vercel["max_request_bytes"] < 4_500_000


# ----------------------------- large images -----------------------------

def _photo(size=(3000, 2000)) -> bytes:
    from PIL import Image
    import random
    img = Image.new("RGB", size)
    rnd = random.Random(1)
    img.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(size[0] * size[1] // 50)]
                * 50)  # noisy: compresses badly, like a real photo
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_large_photo_is_shrunk_to_the_budget_and_sent_once():
    raw = _photo()
    assert len(raw) > file_processor.IMAGE_BUDGET_BYTES
    out = asyncio.run(file_processor.process_uploaded_file("photo.png", raw, "image/png"))
    assert out["category"] == "image" and "base64" not in out  # one copy only: the data URL
    mime, b64 = file_processor.image_parts(out)
    assert mime == "image/jpeg" and len(base64.b64decode(b64)) <= file_processor.IMAGE_BUDGET_BYTES
    assert out["dimensions"] == "3000x2000"  # what the user uploaded, for the model's description


def test_small_image_is_kept_as_is():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGBA", (40, 30), (255, 0, 0, 128)).save(buf, format="PNG")
    out = asyncio.run(file_processor.process_uploaded_file("dot.png", buf.getvalue(), "image/png"))
    assert out["data_url"] == "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def test_attachments_are_normalized_for_the_providers():
    url = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff").decode()
    atts = file_processor.normalize_attachments([
        {"category": "image", "filename": "a.jpg", "data_url": url},
        {"category": "image", "filename": "old.png", "base64": "iVBORw0KGgo=", "mime_type": "image/png"},
        {"category": "image", "filename": "bad", "data_url": "data:text/html;base64,PHNjcmlwdD4="},
        {"category": "pdf", "filename": "doc.pdf", "extracted_text": "x"},
        "not an attachment",
    ])
    assert [a["filename"] for a in atts] == ["a.jpg", "old.png", "doc.pdf"]
    assert atts[0]["base64"] == url.split(",", 1)[1] and atts[0]["mime_type"] == "image/jpeg"
    assert atts[1]["data_url"].startswith("data:image/png;base64,")


# ----------------------------- database paths -----------------------------

def test_migrations_fast_path_when_current():
    assert migrations.current_version() == migrations.MIGRATIONS[-1].version
    t = time.perf_counter()
    assert migrations.migrate() == []
    assert time.perf_counter() - t < 2


# ----------------------------- error monitoring -----------------------------

def _row(fp):
    return db.query_one("SELECT times_seen, resolved, source FROM error_events WHERE fingerprint=%s", (fp,))


def test_errors_are_grouped_by_fingerprint():
    a = monitoring.record(source="server", kind="KeyError", message="'user 42' missing", where="backend/x.py:f")
    b = monitoring.record(source="server", kind="KeyError", message="'user 97' missing", where="backend/x.py:f")
    c = monitoring.record(source="server", kind="KeyError", message="'user 42' missing", where="backend/y.py:g")
    assert a == b != c
    assert _row(a)["times_seen"] >= 2


def test_secrets_never_reach_the_error_table():
    fp = monitoring.record(source="server", kind="RuntimeError",
                           message="bad key sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789 rejected")
    row = db.query_one("SELECT message FROM error_events WHERE fingerprint=%s", (fp,))
    assert "abcdefghijklmnop" not in row["message"]


def test_alert_on_new_and_reopened_errors(monkeypatch):
    sent = []
    monkeypatch.setenv("ALERT_WEBHOOK_URL", "https://hooks.example.com/x")
    monkeypatch.setattr(monitoring.httpx, "post", lambda url, json, timeout: sent.append(json["text"]))
    kind = f"AlertTest{time.time_ns()}"
    fp = monitoring.record(source="server", kind=kind, message="boom")
    monitoring.record(source="server", kind=kind, message="boom")
    assert len(sent) == 1 and "Nouvelle erreur" in sent[0]
    monitoring.resolve(fp)
    monitoring.record(source="server", kind=kind, message="boom")
    assert len(sent) == 2 and "revenue" in sent[1] and not _row(fp)["resolved"]


def test_unhandled_exception_is_recorded_and_answered_in_json(client):
    from backend.main import app

    kind = f"CrashTest{time.time_ns()}"
    path = f"/api/__crash_{time.time_ns()}"
    exc_type = type(kind, (RuntimeError,), {})

    async def crash():
        raise exc_type("kaboom")

    app.add_api_route(path, crash, methods=["GET"])
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.get(path)
    assert r.status_code == 500 and r.json()["request_id"]
    row = db.query_one("SELECT times_seen, location, last_request_id FROM error_events WHERE kind=%s", (kind,))
    assert row and row["last_request_id"] == r.json()["request_id"]


def test_browser_reports_and_admin_view(client, user, monkeypatch):
    kind = f"TypeError{time.time_ns()}"
    report = {"kind": kind, "message": "x.map is not a function", "stack": "at App (index-AbCd1234.js:1:99)",
              "url": "https://vasco.example/?code=secret", "component": "in ReelPlayer"}
    assert client.post("/api/errors", json=report).status_code == 202
    assert client.post("/api/errors", json={**report, "url": "/autre"}).status_code == 202  # same group
    assert client.post("/api/errors", json={"kind": "x"}).status_code == 400

    assert client.get("/api/admin/errors", headers=user["headers"]).status_code in (200, 403)
    monkeypatch.setenv("ADMIN_EMAILS", "someone.else@example.com")
    assert client.get("/api/admin/errors", headers=user["headers"]).status_code == 403
    monkeypatch.setenv("ADMIN_EMAILS", user["email"])
    errors = client.get("/api/admin/errors", headers=user["headers"]).json()["errors"]
    mine = [e for e in errors if e["kind"] == kind]
    assert len(mine) == 1 and mine[0]["times_seen"] == 2 and mine[0]["source"] == "client"
    assert "secret" not in mine[0]["location"]
    fp = mine[0]["fingerprint"]
    assert client.post(f"/api/admin/errors/{fp}/resolve", headers=user["headers"]).status_code == 200
    assert not [e for e in client.get("/api/admin/errors", headers=user["headers"]).json()["errors"]
                if e["kind"] == kind]
    stats = client.get("/api/admin/stats", headers=user["headers"]).json()
    assert "open_groups" in stats["errors"]


def test_client_reports_are_rate_limited(client):
    codes = [client.post("/api/errors", json={"kind": "E", "message": f"m{i}"}).status_code for i in range(22)]
    assert codes.count(202) == 20 and codes[-1] == 429


def test_purge_keeps_the_table_small(monkeypatch):
    monkeypatch.setattr(monitoring, "MAX_ROWS", 3)
    for i in range(5):
        monitoring.record(source="server", kind=f"Purge{i}{time.time_ns()}", message="m")
    monitoring.purge()
    assert db.query_one("SELECT COUNT(*) AS n FROM error_events")["n"] <= 3
