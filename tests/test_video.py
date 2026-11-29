"""AI video: character consistency, formats, synced captions, cloud storage (S3 presigning + upload flow).

The storage flow runs against any S3-compatible endpoint given in S3_TEST_ENDPOINT (e.g. a local
`moto_server -p 54330`); without it, only the parts that need no server run."""
import asyncio
import datetime as dt
import json
import os
import urllib.parse
import uuid

import httpx
import pytest

from backend import darija, images, storage
from backend.agent import tools


# ----------------------------- S3 presigning -----------------------------
def test_presign_matches_the_aws_reference_example():
    # "Example: presigned URL" of the AWS Signature V4 documentation.
    url = storage.presign("GET", "examplebucket.s3.amazonaws.com", "/test.txt", region="us-east-1",
                          access_key="AKIAIOSFODNN7EXAMPLE", secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                          expires=86400, now=dt.datetime(2013, 5, 24, tzinfo=dt.timezone.utc))
    assert url.endswith("X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404")
    assert "X-Amz-Credential=AKIAIOSFODNN7EXAMPLE%2F20130524%2Fus-east-1%2Fs3%2Faws4_request" in url


# ----------------------------- create_video -----------------------------
def _video(**extra):
    args = {"title": "Amine", "scenes": [{"narration": "Salam", "image_prompt": "a boy waving"},
                                         {"narration": "Yallah", "image_prompt": "a boy on a camel"}], **extra}
    out = asyncio.run(tools.tool_create_video(args))
    assert out.ok
    return out.video


def _params(url):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))


def test_video_has_signed_images_for_every_format_with_one_seed():
    v = _video(aspect="16:9", transition="slide", music="calm")
    assert v["aspect"] == "16:9" and v["transition"] == "slide" and v["music"] == "calm"
    seeds = set()
    for scene in v["scenes"]:
        assert set(scene["images"]) == {"9:16", "16:9", "1:1"} and scene["image"] == scene["images"]["16:9"]
        for url in scene["images"].values():
            q = _params(url)
            assert images.verify(q["p"], int(q["w"]), int(q["h"]), int(q["s"]), q["sig"], q.get("r", ""), q.get("m", ""))
            seeds.add(q["s"])
    assert len(seeds) == 1  # same seed in every scene: same look and light


def test_character_is_drawn_from_one_reference_sheet():
    v = _video(character="a Moroccan boy, curly black hair, red hoodie with a yellow star")
    sheet = v["character_sheet"]
    assert sheet.startswith("/api/image?") and "no text" in _params(sheet)["p"]
    for scene in v["scenes"]:
        q = _params(scene["image"])
        assert q["r"] == sheet and q["m"] == images.REFERENCE_MODEL
    assert "character_sheet" in _video() and _video()["character_sheet"] == ""  # no character: plain prompts


def test_reference_and_model_are_covered_by_the_signature(client):
    v = _video(character="a girl with a green scarf")
    q = _params(v["scenes"][0]["image"])
    forged = dict(q, r="/api/image?p=someone-else")
    assert client.get("/api/image", params=forged).status_code == 403
    forged = dict(q, m="some-paid-model")
    assert client.get("/api/image", params=forged).status_code == 403


def test_reference_is_only_sent_when_reachable(monkeypatch):
    monkeypatch.setenv("APP_URL", "http://localhost:8000")
    assert images.public_base_url() == ""
    monkeypatch.setenv("APP_URL", "https://vasco.example.com/")
    assert images.public_base_url() == "https://vasco.example.com"


# ----------------------------- Synced captions -----------------------------
def test_word_times_are_shifted_across_voice_parts(monkeypatch):
    async def fake_chunk(text, voice, rate, words=False):
        audio = b"\x00" * int(darija.MP3_BYTES_PER_SECOND * 2)  # 2 s of audio per part
        return audio, [{"w": text.split()[0], "start": 0.1, "end": 0.5}] if words else []

    monkeypatch.setattr(darija, "_tts_chunk", fake_chunk)
    monkeypatch.setattr(darija, "split_by_voice", lambda t: [("fr", "Bonjour tout"), ("en", "Hello world")])
    audio, lang, words = asyncio.run(darija.synthesize_speech_timed("Bonjour tout Hello world"))
    assert [w["w"] for w in words] == ["Bonjour", "Hello"]
    assert words[0]["start"] == 0.1 and words[1]["start"] == pytest.approx(2.1)


def test_timed_tts_endpoint(client, user, monkeypatch):
    from backend import main

    async def fake(text, gender="male"):
        return b"ID3fake", "fr-FR", [{"w": "Bonjour", "start": 0.1, "end": 0.6}]

    monkeypatch.setattr(main, "synthesize_speech_timed", fake)
    r = client.post("/api/tts", headers=user["headers"], json={"text": "Bonjour", "timed": True})
    body = r.json()
    assert r.status_code == 200 and body["words"][0]["w"] == "Bonjour" and body["audio"] and body["mime"] == "audio/mpeg"


# ----------------------------- Cloud storage -----------------------------
def test_storage_disabled_without_configuration(client, user, monkeypatch):
    for k in ("S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert client.get("/api/videos/config").json()["enabled"] is False
    r = client.post("/api/videos", headers=user["headers"], json={"size_bytes": 1000})
    assert r.status_code == 400 and "configuré" in r.json()["detail"]


S3_TEST_ENDPOINT = os.getenv("S3_TEST_ENDPOINT", "").strip()
needs_s3 = pytest.mark.skipif(not S3_TEST_ENDPOINT, reason="set S3_TEST_ENDPOINT (e.g. moto_server) to run")


@pytest.fixture
def s3(monkeypatch):
    bucket = "vasco-test-" + uuid.uuid4().hex[:8]
    monkeypatch.setenv("S3_ENDPOINT", S3_TEST_ENDPOINT)
    monkeypatch.setenv("S3_BUCKET", bucket)
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("S3_REGION", "us-east-1")
    monkeypatch.delenv("S3_PUBLIC_BASE_URL", raising=False)
    assert httpx.put(storage.object_url("PUT", "", 60).replace(f"/{bucket}/?", f"/{bucket}?")).status_code == 200
    return bucket


def _upload(client, user, data=b"\x00\x00\x00\x18ftypmp42fake-mp4", **extra):
    r = client.post("/api/videos", headers=user["headers"],
                    json={"title": "Mon reel", "size_bytes": len(data), "duration_s": 12.4, "aspect": "9:16", **extra})
    assert r.status_code == 200, r.text
    slot = r.json()
    put = httpx.put(slot["upload_url"], content=data, headers=slot["headers"])
    assert put.status_code == 200, put.text
    return slot


@needs_s3
def test_upload_list_watch_and_delete(client, user, s3):
    data = b"\x00\x00\x00\x18ftypmp42" + os.urandom(2048)
    slot = _upload(client, user, data)
    done = client.post(f"/api/videos/{slot['id']}/complete", headers=user["headers"]).json()
    assert done["size_bytes"] == len(data) and done["title"] == "Mon reel"
    listed = client.get("/api/videos", headers=user["headers"]).json()["videos"]
    assert [v["id"] for v in listed] == [slot["id"]]
    assert httpx.get(listed[0]["url"]).content == data  # the presigned link plays the file
    assert client.delete(f"/api/videos/{slot['id']}", headers=user["headers"]).status_code == 200
    assert client.get("/api/videos", headers=user["headers"]).json()["videos"] == []
    assert httpx.get(listed[0]["url"]).status_code == 404  # gone from the bucket too


@needs_s3
def test_complete_requires_the_file_and_videos_are_private(client, user, other_user, s3):
    r = client.post("/api/videos", headers=user["headers"], json={"size_bytes": 10})
    vid = r.json()["id"]
    assert client.post(f"/api/videos/{vid}/complete", headers=user["headers"]).status_code == 400  # nothing uploaded
    assert client.post(f"/api/videos/{vid}/complete", headers=other_user["headers"]).status_code == 404
    assert client.delete(f"/api/videos/{vid}", headers=other_user["headers"]).status_code == 404
    assert client.post("/api/videos", headers=user["headers"],
                       json={"size_bytes": (storage.MAX_VIDEO_MB + 1) * 1024 * 1024}).status_code == 400


@needs_s3
def test_account_deletion_removes_the_files(client, s3):
    from tests.conftest import PASSWORD, _register
    u = _register(client)
    slot = _upload(client, u)
    url = client.post(f"/api/videos/{slot['id']}/complete", headers=u["headers"]).json()["url"]
    assert httpx.get(url).status_code == 200
    r = client.post("/api/profile/delete", headers=u["headers"], json={"password": PASSWORD})
    assert r.status_code == 200, r.text
    assert httpx.get(url).status_code == 404
