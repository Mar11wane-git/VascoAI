"""Gemini as the image engine (simulated API): the request, the character reference sent as an input image,
aspect ratios, and the fallback to Pollinations when Gemini refuses (no billing, quota)."""
import asyncio
import base64
import json

import httpx
import pytest

from backend import images
from tests.fakes import RouterAPI, json_response, mock_httpx

PNG = b"\x89PNG\r\n\x1a\n" + b"scene-bytes"
SHEET = b"\x89PNG\r\n\x1a\n" + b"sheet-bytes"
JPEG = b"\xff\xd8\xff\xe0" + b"pollinations"
GEMINI = f"POST generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-image:generateContent"


def gemini_ok(data=PNG):
    return json_response({"candidates": [{"content": {"parts": [
        {"text": "Here is your image"}, {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(data).decode()}}]}}]})


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("IMAGE_PROVIDER", "auto")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestKey000000000000000000000000000")
    monkeypatch.delenv("GEMINI_IMAGE_MODEL", raising=False)
    monkeypatch.setenv("POLLINATIONS_API_KEY", "")
    monkeypatch.setattr(images, "_gemini_paused_until", 0.0)
    monkeypatch.setattr(images, "_REF_CACHE", images.OrderedDict())
    api = RouterAPI()
    mock_httpx(monkeypatch, api.handler)
    return api


def run(coro):
    return asyncio.run(coro)


def test_aspect_ratios():
    assert images.gemini_aspect(720, 1280) == "9:16"
    assert images.gemini_aspect(1280, 720) == "16:9"
    assert images.gemini_aspect(1024, 1024) == "1:1"
    assert images.gemini_aspect(1536, 256) == "21:9"


def test_gemini_draws_the_image(gemini):
    gemini.routes[GEMINI] = gemini_ok()
    data, ctype = run(images.fetch_image("un phare au coucher du soleil", 1280, 720, 7))
    assert (data, ctype) == (PNG, "image/png")
    req = gemini.requests[0]
    assert req.headers["x-goog-api-key"].startswith("AIza")
    body = json.loads(req.content)
    assert body["generationConfig"] == {"responseModalities": ["IMAGE"], "imageConfig": {"aspectRatio": "16:9"}}
    assert "un phare au coucher du soleil" in body["contents"][0]["parts"][0]["text"]


def test_video_scenes_get_the_same_reference_sheet_locally(gemini, monkeypatch):
    monkeypatch.setenv("APP_URL", "http://localhost:8000")  # not reachable from outside: kept in memory
    gemini.routes[GEMINI] = [gemini_ok(SHEET), gemini_ok(PNG), gemini_ok(PNG)]
    sheet = images.image_url("character reference sheet, a boy in a red hoodie", 720, 1280, 5, model="klein")
    for scene in ("the boy in Marrakech", "the boy on a camel"):
        assert run(images.fetch_image(scene, 720, 1280, 5, ref=sheet, model="klein"))[0] == PNG
    assert len(gemini.requests) == 3  # the sheet once, then two scenes
    for req in gemini.requests[1:]:
        parts = json.loads(req.content)["contents"][0]["parts"]
        assert "reference image" in parts[0]["text"]
        assert base64.b64decode(parts[1]["inline_data"]["data"]) == SHEET


def test_online_the_reference_is_read_back_through_the_cdn(gemini, monkeypatch):
    monkeypatch.setenv("APP_URL", "https://vasco.example")
    sheet = images.image_url("character reference sheet, a girl with a blue scarf", 720, 1280, 9, model="klein")
    gemini.routes["GET vasco.example/api/image"] = httpx.Response(200, content=SHEET,
                                                                  headers={"content-type": "image/png"})
    gemini.routes[GEMINI] = gemini_ok()
    run(images.fetch_image("the girl at the beach", 720, 1280, 9, ref=sheet, model="klein"))
    assert gemini.requests[0].url.host == "vasco.example"
    parts = json.loads(gemini.requests[1].content)["contents"][0]["parts"]
    assert base64.b64decode(parts[1]["inline_data"]["data"]) == SHEET


def test_forged_reference_links_are_ignored(gemini):
    gemini.routes[GEMINI] = gemini_ok()
    forged = "/api/image?p=anything&w=512&h=512&s=1&sig=0000"
    run(images.fetch_image("a cat", 512, 512, 1, ref=forged))
    assert len(gemini.requests) == 1  # nothing fetched for the forged link
    assert len(json.loads(gemini.requests[0].content)["contents"][0]["parts"]) == 1


def test_without_billing_it_falls_back_and_pauses_gemini(gemini):
    gemini.routes[GEMINI] = json_response({"error": {"code": 429, "message": "free_tier_requests, limit: 0"}}, 429)
    gemini.routes["GET image.pollinations.ai/prompt/a fox"] = httpx.Response(
        200, content=JPEG, headers={"content-type": "image/jpeg"})
    assert run(images.fetch_image("a fox", 512, 512, 1))[0] == JPEG
    assert not images.gemini_images_enabled()
    status = images.engine_status()
    assert status["engine"] == "pollinations" and status["gemini_paused_s"] > 500
    run(images.fetch_image("a fox", 512, 512, 1))
    assert sum(1 for r in gemini.requests if r.url.host.startswith("generativelanguage")) == 1  # not retried


def test_blocked_prompt_falls_back_without_pausing(gemini):
    gemini.routes[GEMINI] = json_response({"promptFeedback": {"blockReason": "SAFETY"}})
    gemini.routes["GET image.pollinations.ai/prompt/x"] = httpx.Response(
        200, content=JPEG, headers={"content-type": "image/jpeg"})
    assert run(images.fetch_image("x", 512, 512, 1))[0] == JPEG
    assert images.gemini_images_enabled()  # one refused prompt says nothing about the next ones


def test_gemini_can_be_turned_off(gemini, monkeypatch):
    monkeypatch.setenv("IMAGE_PROVIDER", "pollinations")
    gemini.routes["GET image.pollinations.ai/prompt/a dog"] = httpx.Response(
        200, content=JPEG, headers={"content-type": "image/jpeg"})
    run(images.fetch_image("a dog", 512, 512, 1))
    assert all(not r.url.host.startswith("generativelanguage") for r in gemini.requests)
