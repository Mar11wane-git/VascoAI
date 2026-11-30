"""Unit tests of the helpers around the agent: language detection and speech text, web search (simulated
Google News and Wikipedia), speech-to-text (simulated Gemini), the image proxy's fallbacks, and file reading
(PDF, Word, text). No network, no database."""
import asyncio
import io
import json

import httpx
import pytest

from backend import darija, file_processor, images, voice, web_search
from tests.fakes import RouterAPI, json_response, mock_httpx


def run(coro):
    return asyncio.run(coro)


# ----------------------------- language -----------------------------

@pytest.mark.parametrize("text,darija_expected,script_ar", [
    ("wach kayn chi match lyoum ?", True, False),
    ("3afak 3awni f had l code", True, False),
    ("شنو هو الجو اليوم ف كازا؟ بغيت نعرف", True, True),
    ("Quelle est la capitale du Canada ?", False, False),
    ("What is the weather like today?", False, False),
    ("ما هي عاصمة كندا؟", False, True),
])
def test_darija_detection(text, darija_expected, script_ar):
    d = darija.detect_darija(text)
    assert d["is_arabic_script"] is script_ar
    # Arabic script always gets the Moroccan voice; `is_darija_strict` tells Darija from Standard Arabic.
    assert (d.get("is_darija_strict", d["is_darija"]) if script_ar else d["is_darija"]) is darija_expected
    if text.startswith("What"):
        assert d["lang"].startswith("en")


def test_short_reply_keeps_the_conversation_language():
    msgs = [{"role": "user", "content": "wach nta mzyan khoya ?"},
            {"role": "assistant", "content": "ah mzyan, w nta labas ?"},
            {"role": "user", "content": "ok"}]
    assert darija.detect_conversation_language(msgs)["is_darija"]
    assert not darija.detect_conversation_language([{"role": "user", "content": "ok"}])["is_darija"]


def test_speech_text_drops_what_must_not_be_read():
    raw = "## Titre\n- **Point** un : voir [le site](https://x.example) 😀\n```py\nprint(1)\n```\n| a | b |"
    out = darija.clean_text_for_speech(raw)
    for gone in ("##", "**", "https", "print(1)", "😀", "```"):
        assert gone not in out
    assert "le site" in out and "Point" in out
    long = ("Phrase. " * 400).strip()
    assert len(darija.clean_text_for_speech(long)) <= darija.TTS_MAX_CHARS


def test_mixed_text_is_split_by_voice():
    parts = darija.split_by_voice("مرحبا بيك، c'est très simple : الكود خدام mzyan")
    langs = [lang for lang, _ in parts]
    assert langs[0] == "ar" and "fr" in langs
    assert "".join(chunk for _, chunk in parts).replace(" ", "") == \
        "مرحبا بيك، c'est très simple : الكود خدام mzyan".replace(" ", "")


def test_voice_strip_for_speech():
    assert voice._strip_for_speech("Voici `x` et [un lien](http://a.b) ![img](i.png) # titre") == \
        "Voici x et un lien titre"


# ----------------------------- web search -----------------------------

RSS = """<?xml version="1.0"?><rss><channel>
<item><title>Le Maroc qualifié pour la finale</title><link>https://news.example/1</link>
<pubDate>Sun, 29 Nov 2026 10:00:00 GMT</pubDate><source>Hespress</source>
<description>&lt;a href="x"&gt;Les Lions de l'Atlas&lt;/a&gt; gagnent</description></item>
<item><title>Le Maroc qualifié pour la finale</title><link>https://news.example/dup</link></item>
<item><title>Autre nouvelle</title><link>https://news.example/2</link></item>
</channel></rss>"""


@pytest.fixture
def search_api(monkeypatch):
    api = RouterAPI({
        "GET news.google.com/rss/search": httpx.Response(200, text=RSS, headers={"content-type": "application/xml"}),
        "GET fr.wikipedia.org/w/api.php": json_response({"query": {"search": [
            {"title": "Équipe du Maroc de football", "snippet": "La <span>sélection</span> nationale"}]}}),
    })
    mock_httpx(monkeypatch, api.handler)
    monkeypatch.setattr(web_search, "_HTTP_CLIENT", None)  # a fresh shared client, on the simulated network
    return api


def test_web_search_merges_news_and_wikipedia_without_duplicates(search_api):
    results = run(web_search.perform_web_search("Est-ce que le Maroc est en finale ?"))
    titles = [r["title"] for r in results]
    assert titles.count("Le Maroc qualifié pour la finale") == 1
    assert "Équipe du Maroc de football (Wikipédia)" in titles
    news = next(r for r in results if r["type"] == "news")
    assert news["source"] == "Hespress" and "Les Lions de l'Atlas gagnent" in news["snippet"]
    assert "<a" not in news["snippet"]
    wiki = next(r for r in results if r["type"] == "wiki")
    assert wiki["snippet"] == "La sélection nationale" and wiki["url"].startswith("https://fr.wikipedia.org/wiki/")
    brief = web_search.format_search_results_for_prompt(results)
    assert "Le Maroc qualifié pour la finale" in brief and "(Hespress)" in brief


def test_web_search_survives_a_failing_source(search_api):
    search_api.routes["GET news.google.com/rss/search"] = httpx.Response(503, text="down")
    results = run(web_search.perform_web_search("Maroc football"))
    assert [r["type"] for r in results] == ["wiki"]


def test_when_to_search():
    assert not web_search.should_run_live_search("salam")
    assert not web_search.should_run_live_search("écris un code python qui trie une liste")
    assert not web_search.should_run_live_search("résultats du match Maroc France", web_toggle_enabled=False)
    assert web_search.should_run_live_search("résultats du match Maroc France")
    assert "match" in web_search.extract_clean_keywords("Quel est le score du match d'hier ?")


# ----------------------------- speech to text -----------------------------

def gemini_text(obj):
    return json_response({"candidates": [{"content": {"parts": [{"text": json.dumps(obj, ensure_ascii=False)}]}}]})


def test_transcription_moves_to_the_next_model_when_one_fails(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestKey000000000000000000000000000")
    first, second = voice.STT_MODELS[0], voice.STT_MODELS[1]
    api = RouterAPI({
        f"POST generativelanguage.googleapis.com/v1beta/models/{first}:generateContent":
            json_response({"error": {"message": "overloaded"}}, 503),
        f"POST generativelanguage.googleapis.com/v1beta/models/{second}:generateContent":
            gemini_text({"text": "سلام، كيداير؟", "lang": "ar-MA"}),
    })
    mock_httpx(monkeypatch, api.handler)
    out = run(voice.transcribe_audio(b"RIFF....WAVE", "audio/webm;codecs=opus"))
    assert out == {"text": "سلام، كيداير؟", "lang": "ar-MA"}
    sent = json.loads(api.requests[-1].content)
    assert sent["contents"][0]["parts"][0]["inline_data"]["mime_type"] == "audio/webm"


def test_transcription_retries_without_thinking_settings(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestKey000000000000000000000000000")
    first = voice.STT_MODELS[0]
    api = RouterAPI({f"POST generativelanguage.googleapis.com/v1beta/models/{first}:generateContent": [
        json_response({"error": {"message": "thinking level is not supported"}}, 400),
        gemini_text({"text": "bonjour", "lang": "fr-FR"}),
    ]})
    mock_httpx(monkeypatch, api.handler)
    assert run(voice.transcribe_audio(b"x", "audio/wav"))["text"] == "bonjour"
    assert "thinkingConfig" not in json.loads(api.requests[1].content)["generationConfig"]


def test_transcription_without_key_or_working_model(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    with pytest.raises(voice.VoiceError):
        run(voice.transcribe_audio(b"x", "audio/wav"))
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestKey000000000000000000000000000")
    mock_httpx(monkeypatch, lambda r: json_response({"error": {"message": "quota exceeded"}}, 429))
    with pytest.raises(voice.VoiceError) as e:
        run(voice.transcribe_audio(b"x", "audio/wav"))
    assert "quota exceeded" in str(e.value)


# ----------------------------- image proxy -----------------------------

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 100


def test_image_falls_back_to_the_free_endpoint_when_the_key_is_out_of_pollen(monkeypatch):
    monkeypatch.setenv("POLLINATIONS_API_KEY", "pk_test")
    monkeypatch.setenv("APP_URL", "https://vasco.example")
    ref = images.image_url("character sheet", 720, 1280, 5, model=images.REFERENCE_MODEL)
    api = RouterAPI({
        "GET gen.pollinations.ai/image/a cat": json_response({"error": "needs a paid balance"}, 402),
        "GET image.pollinations.ai/prompt/a cat": httpx.Response(200, content=JPEG,
                                                                 headers={"content-type": "image/jpeg"}),
    })
    mock_httpx(monkeypatch, api.handler)
    data, ctype = run(images.fetch_image("a cat", 512, 512, 7, ref=ref, model="klein"))
    assert data == JPEG and ctype == "image/jpeg"
    keyed = api.requests[0].url.params
    assert keyed["model"] == "klein" and keyed["image"] == "https://vasco.example" + ref
    assert api.requests[0].headers["authorization"] == "Bearer pk_test"
    assert "authorization" not in api.requests[1].headers


def test_image_models_are_limited_and_local_references_are_not_sent(monkeypatch):
    monkeypatch.setenv("POLLINATIONS_API_KEY", "pk_test")
    monkeypatch.setenv("APP_URL", "http://localhost:8000")  # not reachable from Pollinations
    api = RouterAPI({"GET gen.pollinations.ai/image/a dog": httpx.Response(
        200, content=JPEG, headers={"content-type": "image/jpeg"})})
    mock_httpx(monkeypatch, api.handler)
    run(images.fetch_image("a dog", 512, 512, 1, ref="/api/image?p=x", model="some-paid-model"))
    params = api.requests[0].url.params
    assert params["model"] == images.MODEL and "image" not in params


def test_anonymous_rate_limit_is_waited_out(monkeypatch):
    monkeypatch.setenv("POLLINATIONS_API_KEY", "")
    waits = []

    async def no_sleep(s):
        waits.append(s)

    monkeypatch.setattr(images.asyncio, "sleep", no_sleep)
    api = RouterAPI({"GET image.pollinations.ai/prompt/a fox": [
        httpx.Response(429, text="Rate limit. Retry after 12s"),
        httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"}),
    ]})
    mock_httpx(monkeypatch, api.handler)
    assert run(images.fetch_image("a fox", 512, 512, 1))[0] == JPEG
    assert waits == [13]
    mock_httpx(monkeypatch, lambda r: httpx.Response(500, text="boom"))
    with pytest.raises(images.ImageError) as e:
        run(images.fetch_image("a fox", 512, 512, 1))
    assert e.value.status == 502


def test_free_api_at_capacity_is_retried(monkeypatch):
    """Pollinations' free API answers 503 'at its limit right now. Retry after 10s' when it is busy."""
    monkeypatch.setenv("POLLINATIONS_API_KEY", "")
    waits = []

    async def no_sleep(s):
        waits.append(s)

    monkeypatch.setattr(images.asyncio, "sleep", no_sleep)
    busy = httpx.Response(503, json={"status": 503, "error": {"code": "SERVICE_UNAVAILABLE", "message":
                          "The Classic API is at its limit right now. Retry after 10s, or get full access"}})
    api = RouterAPI({"GET image.pollinations.ai/prompt/a pear": [
        busy, busy, httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})]})
    mock_httpx(monkeypatch, api.handler)
    assert run(images.fetch_image("a pear", 512, 512, 1))[0] == JPEG
    assert waits == [11, 11]
    api.routes["GET image.pollinations.ai/prompt/a pear"] = [busy]
    with pytest.raises(images.ImageError) as e:
        run(images.fetch_image("a pear", 512, 512, 1))
    assert e.value.status == 503  # "try again later", not a server fault


# ----------------------------- reading files -----------------------------

def _pdf(text: str) -> bytes:
    """A minimal one-page PDF showing `text`."""
    stream = f"BT /F1 18 Tf 20 100 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for i, o in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % i + o + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, xref))
    return out.getvalue()


def test_pdf_text_is_extracted():
    out = run(file_processor.process_uploaded_file("cv.pdf", _pdf("Bonjour Vasco"), "application/pdf"))
    assert out["category"] == "pdf" and out["pages"] == 1
    assert "Bonjour Vasco" in out["extracted_text"]


def test_broken_pdf_is_an_error_not_a_crash():
    out = run(file_processor.process_uploaded_file("x.pdf", b"%PDF-1.4 garbage", "application/pdf"))
    assert out["category"] == "error"


def test_word_document_text_and_tables():
    import docx
    d = docx.Document()
    d.add_paragraph("Rapport annuel")
    table = d.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text, table.rows[0].cells[1].text = "Ventes", "1200"
    buf = io.BytesIO()
    d.save(buf)
    out = run(file_processor.process_uploaded_file("r.docx", buf.getvalue(), ""))
    assert out["category"] == "document"
    assert "Rapport annuel" in out["extracted_text"] and "Ventes | 1200" in out["extracted_text"]


def test_text_files_encoding_and_truncation():
    out = run(file_processor.process_uploaded_file("notes.txt", "café crème".encode("latin-1"), "text/plain"))
    assert out["extracted_text"] == "café crème"
    big = run(file_processor.process_uploaded_file("log.log", b"x" * 70_000, ""))
    assert len(big["extracted_text"]) < 61_000 and "tronqué" in big["extracted_text"]
    code = run(file_processor.process_uploaded_file("app.py", b"print('hi')\n", ""))
    assert code["category"] == "code" and code["lines"] == 2
