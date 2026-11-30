"""A whole user journey through the real app (API, database, agent loop, tools), with only the AI provider
simulated: sign up in a browser, set the profile, attach a document and a photo, ask the agent (which calls
a tool), keep the conversation, see the usage, sign out and back in."""
import base64
import io
import json
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import PASSWORD, needs_db
from tests.fakes import mock_httpx

pytestmark = needs_db


def _sse(*chunks):
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def _events(text):
    return [json.loads(line[5:]) for line in text.splitlines() if line.startswith("data:")]


@pytest.fixture
def browser(client):
    from backend.main import app
    with TestClient(app) as c:
        yield c


def test_user_journey(browser, monkeypatch):
    from PIL import Image
    import docx

    email = f"journey.{uuid.uuid4().hex[:10]}@example.com"

    # 1. Sign up: signed in by an HttpOnly cookie, the token never reaches the page.
    r = browser.post("/api/auth/register", json={"name": "Salma Journey", "email": email, "password": PASSWORD})
    assert r.status_code == 200 and "token" not in r.text
    me = browser.post("/api/auth/me").json()["user"]
    assert me["email"] == email

    # 2. Profile and preferences.
    assert browser.put("/api/profile", json={"city": "Rabat", "pref_web_search": False,
                                             "system_prompt": "Réponds court."}).status_code == 200
    profile = browser.get("/api/profile").json()
    assert profile["profile"]["city"] == "Rabat" and profile["profile"]["pref_web_search"] is False

    # 3. Attach a Word document and a photo.
    d = docx.Document()
    d.add_paragraph("Budget 2027 : 4500 dirhams par mois")
    doc_buf = io.BytesIO()
    d.save(doc_buf)
    img_buf = io.BytesIO()
    Image.new("RGB", (64, 48), (10, 120, 200)).save(img_buf, format="JPEG")
    files = []
    for name, data, ctype in [("budget.docx", doc_buf.getvalue(), "application/octet-stream"),
                              ("photo.jpg", img_buf.getvalue(), "image/jpeg")]:
        up = browser.post("/api/upload", files={"files": (name, data, ctype)})
        assert up.status_code == 200, up.text
        files += up.json()["files"]
    assert [f["category"] for f in files] == ["document", "image"]
    attachments = [{k: f[k] for k in ("filename", "category", "extracted_text", "data_url") if k in f} for f in files]

    # 4. Ask the agent. The (simulated) model calls the calculator, then answers from its result.
    seen = []

    def openai(request):
        body = json.loads(request.content)
        seen.append(body)
        if len(seen) == 1:
            return _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {
                "name": "calculator", "arguments": json.dumps({"expression": "4500*12"})}}]}, "finish_reason": None}]},
                {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
        return _sse({"choices": [{"delta": {"content": "Sur un an : 54 000 dirhams."}, "finish_reason": "stop"}],
                     "usage": {"prompt_tokens": 900, "completion_tokens": 12}})

    mock_httpx(monkeypatch, openai)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-journey-000000000000")
    question = "Combien ça fait sur un an ?"
    r = browser.post("/api/agent/stream", json={
        "provider": "openai", "model": "gpt-5-mini", "web_search": False, "system_prompt": "Réponds court.",
        "messages": [{"role": "user", "content": question}], "attachments": attachments})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = _events(r.text)
    assert [e["type"] for e in events][0] == "start" and events[-1]["type"] == "done"
    assert any(e["type"] == "tool_end" and e["ok"] and "54000" in (e["summary"] + e["preview"]).replace(" ", "")
               for e in events)
    answer = "".join(e["text"] for e in events if e["type"] == "text")
    assert answer == "Sur un an : 54 000 dirhams."

    # What the model received: the document's text, the photo, the user's own instructions, no web tools.
    first = seen[0]
    user_msg = first["messages"][-1]
    assert user_msg["content"][0]["text"].count("4500 dirhams") == 1
    assert user_msg["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert "Réponds court." in first["messages"][0]["content"]
    assert "web_search" not in [t["function"]["name"] for t in first["tools"]]
    assert any(m["role"] == "tool" and "54000" in m["content"].replace(" ", "") for m in seen[1]["messages"])

    # 5. The conversation is kept on the account.
    conv = {"title": "Budget", "created_at": 1_700_000_000_000, "messages": [
        {"role": "user", "content": question, "attachments": [{"filename": "budget.docx", "category": "document"}]},
        {"role": "assistant", "content": answer, "status": "done"}]}
    assert browser.put("/api/conversations/conv_budget", json=conv).status_code == 200
    stored = browser.get("/api/conversations").json()["conversations"]
    assert stored[0]["id"] == "conv_budget" and stored[0]["messages"][1]["content"] == answer

    # 6. Usage: the run, its tool call and its tokens.
    usage = browser.get("/api/profile/usage").json()
    assert json.dumps(usage).count("gpt-5-mini") >= 1
    stats = browser.get("/api/profile").json()["stats"]
    assert stats["messages_sent"] >= 1 and stats["files_uploaded"] >= 2 and stats["tool_calls"] >= 1

    # 7. Sign out, then back in on "another device": the conversation is there.
    assert browser.post("/api/auth/logout").status_code == 200
    assert browser.get("/api/profile").status_code == 401
    with TestClient(browser.app) as other_device:
        assert other_device.post("/api/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200
        convs = other_device.get("/api/conversations").json()["conversations"]
        assert [c["id"] for c in convs] == ["conv_budget"]
