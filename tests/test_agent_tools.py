"""The agent's tools one by one, through execute_tool (argument checks, time limit, errors), with the web
simulated: search (DuckDuckGo + Wikipedia / Google News), page reading (HTML, PDF, redirects, SSRF pinning),
calculator safety, time zones, images, and the opt-in Python sandbox."""
import asyncio
import json
import time

import httpx
import pytest

from backend.agent import tools
from backend.agent.tools import TOOLS, execute_tool
from tests.fakes import RouterAPI, json_response, mock_httpx
from tests.test_units import _pdf

ALL = list(TOOLS)


def call(name, args, allowed=ALL, timeout_s=10.0):
    return asyncio.run(execute_tool(name, args if isinstance(args, str) else json.dumps(args), allowed, timeout_s))


# ----------------------------- execute_tool -----------------------------

def test_arguments_are_checked_against_the_schema():
    out = call("calculator", {"expr": "1+1"})
    assert not out.ok and "expression" in out.content
    out = call("calculator", {"expression": ["1+1"]})
    assert not out.ok and "Invalid arguments" in out.content and "type string" in out.content
    out = call("calculator", "{not json")
    assert not out.ok and out.summary == "Arguments invalides"
    # A bad optional argument falls back to its default (small models often get those wrong).
    out = call("generate_image", {"prompt": "un phare", "width": "very wide", "height": "512"})
    assert out.ok and out.summary == "1024×512"


def test_slow_and_crashing_tools_are_contained(monkeypatch):
    async def slow(args):
        await asyncio.sleep(5)

    async def crash(args):
        raise KeyError("internal detail")

    monkeypatch.setitem(TOOLS, "get_datetime", tools.ToolSpec(**{**TOOLS["get_datetime"].__dict__, "handler": slow}))
    t = time.perf_counter()
    out = call("get_datetime", {}, timeout_s=0.3)
    assert not out.ok and "timed out" in out.content and time.perf_counter() - t < 2
    monkeypatch.setitem(TOOLS, "get_datetime", tools.ToolSpec(**{**TOOLS["get_datetime"].__dict__, "handler": crash}))
    out = call("get_datetime", {})
    assert not out.ok and out.summary == "Échec"


# ----------------------------- web_search -----------------------------

def test_web_search_merges_engines_and_cites_sources(monkeypatch):
    monkeypatch.setattr(tools, "_ddgs_search", lambda q, n, news: [
        {"title": "Python 3.14 released", "url": "https://python.org/news", "snippet": "New version",
         "source": "python.org", "type": "web"},
        {"title": "Duplicate", "url": "https://fr.wikipedia.org/wiki/Python_(langage)", "snippet": "dup",
         "source": "wikipedia", "type": "web"}])
    from backend import web_search
    monkeypatch.setattr(web_search, "_HTTP_CLIENT", None)
    mock_httpx(monkeypatch, RouterAPI({
        "GET fr.wikipedia.org/w/api.php": json_response({"query": {"search": [
            {"title": "Python (langage)", "snippet": "Langage de programmation"}]}}),
        "GET en.wikipedia.org/w/api.php": json_response({"query": {"search": []}}),
    }).handler)
    out = call("web_search", {"query": "python dernière version", "max_results": 5})
    assert out.ok and out.summary == "2 résultat(s)"  # the Wikipedia page was already in the results
    assert "URL: https://python.org/news" in out.content and "markdown links" in out.content
    assert [s["url"] for s in out.sources] == ["https://python.org/news",
                                               "https://fr.wikipedia.org/wiki/Python_(langage)"]


def test_news_search_drops_dates_and_asks_for_recent_items(monkeypatch):
    queries = []
    monkeypatch.setattr(tools, "_ddgs_search", lambda q, n, news: queries.append((q, news)) or [])

    async def rss(keywords, edition="FR", max_items=4):
        queries.append((keywords, edition))
        return []

    monkeypatch.setattr(tools, "fetch_google_news_rss", rss)
    out = call("web_search", {"query": "actualités Maroc 29 novembre 2026 aujourd'hui", "kind": "news"})
    assert out.ok and out.summary == "Aucun résultat"
    assert queries[0] == ("Maroc", True)
    assert ("Maroc when:3d", "MA_FR") in queries


# ----------------------------- fetch_url -----------------------------

PUBLIC_IP = "93.184.216.34"


@pytest.fixture
def web(monkeypatch):
    """Every public name resolves to PUBLIC_IP, except *.internal which resolves to a private address."""
    monkeypatch.setattr(tools, "_resolve_public",
                        lambda host: None if host.endswith(".internal") else PUBLIC_IP)
    api = RouterAPI()
    mock_httpx(monkeypatch, api.handler)
    return api


PAGE = """<html><head><title>Recette du tajine</title><script>steal()</script></head><body>
<nav>menu</nav><article><h1>Tajine aux pruneaux</h1><p>Un plat marocain traditionnel.</p>
<ul><li>500 g d'agneau</li><li>Pruneaux</li></ul></article><footer>pied</footer></body></html>"""


def test_fetch_url_reads_the_article_and_pins_the_checked_address(web):
    web.routes[f"GET {PUBLIC_IP}/recette"] = httpx.Response(200, text=PAGE, headers={"content-type": "text/html"})
    out = call("fetch_url", {"url": "https://cuisine.example/recette"})
    assert out.ok and out.content.startswith("Title: Recette du tajine")
    assert "## Tajine aux pruneaux" in out.content and "- 500 g d'agneau" in out.content
    for gone in ("steal()", "menu", "pied"):
        assert gone not in out.content
    req = web.requests[0]
    assert req.url.host == PUBLIC_IP and req.headers["host"] == "cuisine.example"   # DNS pinning
    assert req.extensions.get("sni_hostname") == "cuisine.example"                  # certificate still checked
    assert out.sources[0]["url"] == "https://cuisine.example/recette"


def test_fetch_url_refuses_a_redirect_to_an_internal_host(web):
    web.routes[f"GET {PUBLIC_IP}/go"] = httpx.Response(302, headers={"location": "http://metadata.internal/latest"})
    out = call("fetch_url", {"url": "https://short.example/go"})
    assert not out.ok and "not a public internet host" in out.content
    assert len(web.requests) == 1


def test_fetch_url_redirect_loop_and_errors(web):
    web.routes[f"GET {PUBLIC_IP}/loop"] = httpx.Response(301, headers={"location": "/loop"})
    assert call("fetch_url", {"url": "https://a.example/loop"}).summary == "Trop de redirections"
    web.routes[f"GET {PUBLIC_IP}/missing"] = httpx.Response(404, text="nope")
    assert call("fetch_url", {"url": "https://a.example/missing"}).summary == "HTTP 404"
    web.routes[f"GET {PUBLIC_IP}/file.zip"] = httpx.Response(200, content=b"PK..",
                                                             headers={"content-type": "application/zip"})
    assert call("fetch_url", {"url": "https://a.example/file.zip"}).summary == "Type non supporté"
    web.routes[f"GET {PUBLIC_IP}/app"] = httpx.Response(200, text="<html><body><div id=root></div></body></html>",
                                                        headers={"content-type": "text/html"})
    assert call("fetch_url", {"url": "https://a.example/app"}).summary == "Page vide"


def test_fetch_url_reads_pdfs_and_caps_the_size(web, monkeypatch):
    web.routes[f"GET {PUBLIC_IP}/doc.pdf"] = httpx.Response(200, content=_pdf("Rapport public 2026"),
                                                            headers={"content-type": "application/pdf"})
    out = call("fetch_url", {"url": "https://gov.example/doc.pdf"})
    assert out.ok and "Rapport public 2026" in out.content
    monkeypatch.setattr(tools, "MAX_FETCH_BYTES", 1000)
    web.routes[f"GET {PUBLIC_IP}/huge"] = httpx.Response(200, text="<p>" + "x" * 50_000 + "</p>",
                                                         headers={"content-type": "text/html"})
    out = call("fetch_url", {"url": "https://a.example/huge", "max_chars": 1000})
    assert len(out.content) < 2500


# ----------------------------- calculator, time, images -----------------------------

@pytest.mark.parametrize("expr", ["__import__('os').system('id')", "().__class__", "open('x')", "9**9**9",
                                  "factorial(100000)", "lambda: 1", "[x for x in range(10**9)]"])
def test_calculator_refuses_anything_but_arithmetic_quickly(expr):
    t = time.perf_counter()
    out = call("calculator", {"expression": expr})
    assert not out.ok and time.perf_counter() - t < 1


@pytest.mark.parametrize("expr,result", [("17% of 2349.5", "399.415"), ("2^10", "1024"), ("sqrt(144)+round(2.6)", "15"),
                                         ("12 × 3 ÷ 4", "9")])
def test_calculator_results(expr, result):
    out = call("calculator", {"expression": expr})
    assert out.ok and out.content.endswith(f"= {result}")


def test_datetime_in_a_time_zone():
    out = call("get_datetime", {"timezone": "Africa/Casablanca"})
    assert out.ok and "Africa/Casablanca:" in out.content
    bad = call("get_datetime", {"timezone": "Mars/Olympus"})
    assert bad.ok and "Unknown timezone" in bad.content


def test_generated_images_are_signed_and_bounded():
    out = call("generate_image", {"prompt": "un chat astronaute " * 100, "width": 99999, "height": 10})
    assert out.ok and out.summary == "1536×256" and out.image_url.startswith("/api/image?")
    assert f"]({out.image_url})" in out.content


# ----------------------------- Python sandbox -----------------------------

def test_python_is_not_offered_unless_enabled(monkeypatch):
    monkeypatch.setenv("AGENT_CODE_EXECUTION", "false")
    assert "run_python" not in [t.name for t in tools.available_tools()]
    out = call("run_python", {"code": "print(1)"}, allowed=[t.name for t in tools.available_tools()])
    assert not out.ok and out.summary == "Outil indisponible"


def test_python_sandbox_runs_isolated_with_a_time_limit(monkeypatch):
    monkeypatch.setenv("AGENT_CODE_TIMEOUT", "3")
    out = call("run_python", {"code": "import os\nprint(sum(range(10)))\nprint(sorted(os.environ))"})
    assert out.ok and "45" in out.content
    assert "OPENAI_API_KEY" not in out.content and "DATABASE_URL" not in out.content  # no secrets inherited
    t = time.perf_counter()
    out = call("run_python", {"code": "while True: pass"})
    assert not out.ok and "Timed out" in out.content and time.perf_counter() - t < 8
