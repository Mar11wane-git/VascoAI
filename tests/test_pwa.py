"""PWA (installable app) for testers: rollout flag, signed tester cookie, install tokens, gated head tags,
manifest, service worker route and the beta opt-in endpoint. See VascoAI-Mobile/MOBILE_ARCHITECTURE.md."""
import pytest

from backend import pwa, security

CODE = "c" * 40
SECRET = "s" * 50


@pytest.fixture
def pwa_env(monkeypatch):
    monkeypatch.setenv("PWA_ROLLOUT", "testers")
    monkeypatch.setenv("PWA_BETA_CODE", CODE)
    monkeypatch.setenv("PWA_BETA_SECRET", SECRET)
    pwa._warned.clear()
    return monkeypatch


# ----------------------------- Rollout flag -----------------------------
def test_rollout_defaults_to_off(monkeypatch):
    for name in ("PWA_ROLLOUT", "PWA_BETA_CODE", "PWA_BETA_SECRET"):
        monkeypatch.delenv(name, raising=False)
    assert pwa.rollout_mode() == "off"
    monkeypatch.setenv("PWA_ROLLOUT", "banana")
    assert pwa.rollout_mode() == "off"


def test_weak_code_or_secret_turns_testers_off(pwa_env, capsys):
    assert pwa.rollout_mode() == "testers"
    weak_code = "w" * 31
    pwa_env.setenv("PWA_BETA_CODE", weak_code)
    assert pwa.rollout_mode() == "off"
    out = capsys.readouterr().out
    assert "PWA_BETA_CODE" in out and weak_code not in out

    pwa_env.setenv("PWA_BETA_CODE", CODE)
    weak_secret = "k" * 42
    pwa_env.setenv("PWA_BETA_SECRET", weak_secret)
    assert pwa.rollout_mode() == "off"
    out = capsys.readouterr().out
    assert "PWA_BETA_SECRET" in out and weak_secret not in out


def test_on_ignores_strength(monkeypatch):
    monkeypatch.setenv("PWA_ROLLOUT", "on")
    monkeypatch.delenv("PWA_BETA_CODE", raising=False)
    monkeypatch.delenv("PWA_BETA_SECRET", raising=False)
    assert pwa.rollout_mode() == "on"


def test_code_matches_only_exact_code(pwa_env):
    assert pwa.code_matches(CODE)
    for wrong in ("", CODE[:-1], CODE + "x"):
        assert not pwa.code_matches(wrong)


# ----------------------------- Tester cookie -----------------------------
def test_cookie_roundtrip_and_expiry(pwa_env):
    value = pwa.make_cookie_value(now=1000)
    assert value.startswith("v1.")
    assert pwa.cookie_valid(value, now=1000)
    assert pwa.cookie_valid(value, now=1000 + 90 * 86400 - 1)
    assert not pwa.cookie_valid(value, now=1000 + 90 * 86400)  # the expiry second itself is already expired
    assert not pwa.cookie_valid(value, now=1000 + 90 * 86400 + 1)
    flipped = value[:-1] + ("A" if value[-1] != "A" else "B")
    assert not pwa.cookie_valid(flipped, now=1000)
    assert not pwa.cookie_valid("v2." + value[3:], now=1000)
    assert not pwa.cookie_valid("garbage", now=1000)
    assert not pwa.cookie_valid("x" * 4096, now=1000)


def test_rotating_secret_revokes_cookie_and_token(pwa_env):
    cookie, token = pwa.make_cookie_value(), pwa.make_install_token()
    assert pwa.cookie_valid(cookie) and pwa.install_token_valid(token)
    pwa_env.setenv("PWA_BETA_SECRET", "z" * 50)
    assert not pwa.cookie_valid(cookie)
    assert not pwa.install_token_valid(token)


# ----------------------------- Install token -----------------------------
def test_install_token_valid_for_24h(pwa_env):
    now = 2_000_000
    token = pwa.make_install_token(now=now)
    assert pwa.install_token_valid(token, now=now)
    assert pwa.install_token_valid(token, now=now + 24 * 3600 - 1)
    assert not pwa.install_token_valid(token, now=now + 24 * 3600)  # the expiry second itself is already expired
    assert not pwa.install_token_valid(token, now=now + 24 * 3600 + 1)
    exp, nonce, sig = token.split(".")
    tampered = ".".join([exp, nonce[:-1] + ("A" if nonce[-1] != "A" else "B"), sig])
    assert not pwa.install_token_valid(tampered, now=now)
    assert pwa.make_install_token(now=now) != pwa.make_install_token(now=now)


# ----------------------------- Enabled per request -----------------------------
def test_enabled_for(pwa_env):
    good = pwa.make_cookie_value()
    pwa_env.setenv("PWA_ROLLOUT", "off")
    assert not pwa.enabled_for({pwa.COOKIE_NAME: good})
    pwa_env.setenv("PWA_ROLLOUT", "testers")
    assert not pwa.enabled_for({})
    assert pwa.enabled_for({pwa.COOKIE_NAME: good})
    assert not pwa.enabled_for({pwa.COOKIE_NAME: good[:-2] + "xx"})
    pwa_env.setenv("PWA_ROLLOUT", "on")
    assert pwa.enabled_for({})


def test_secrets_are_redacted(pwa_env):
    out = security.redact(f"a {CODE} b {SECRET}")
    assert CODE not in out and SECRET not in out


# ----------------------------- HTTP surface -----------------------------
import json  # noqa: E402
import os  # noqa: E402
import time  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX = os.path.join(ROOT, "frontend", "index.html")
VIEWPORT = '<meta name="viewport" content="width=device-width, initial-scale=1.0" />'
GENERIC = "Lien de test invalide ou expiré."


@pytest.fixture
def client():
    from backend.main import app
    security.reset("pwa-beta", "testclient", 600)
    with TestClient(app) as c:
        yield c
    security.reset("pwa-beta", "testclient", 600)


def _opt_in(client):
    r = client.post("/api/pwa/beta", json={"code": CODE})
    assert r.status_code == 200 and r.json() == {"status": "on"}
    return r


def test_flag_off_html_only_gains_the_off_meta(client, monkeypatch):
    monkeypatch.setenv("PWA_ROLLOUT", "off")
    original = open(INDEX, encoding="utf-8").read()
    r = client.get("/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    expected = original.replace("</head>", '<meta name="vasco-pwa" content="off"></head>', 1)
    assert r.text == expected
    for absent in ("manifest", "apple-mobile-web-app", "viewport-fit"):
        assert absent not in r.text


def test_index_without_cookie_in_testers_mode_is_off(client, pwa_env):
    r = client.get("/")
    assert 'name="vasco-pwa" content="off"' in r.text and "manifest" not in r.text


def test_index_with_cookie_is_on(client, pwa_env):
    _opt_in(client)
    r = client.get("/")
    assert 'name="vasco-pwa" content="on"' in r.text
    for tag in pwa.head_tags():
        assert tag in r.text
    assert VIEWPORT in r.text and "viewport-fit" not in r.text


def test_inject_head_edge_cases():
    assert pwa.inject_head("<html><body>x</body></html>", True) == "<html><body>x</body></html>"
    out = pwa.inject_head("<head></head><template><head></head></template>", False)
    assert out == '<head><meta name="vasco-pwa" content="off"></head><template><head></head></template>'


def test_query_string_never_sets_cookie(client, pwa_env):
    for query in (f"pwa-beta={CODE}", f"pwa-install={pwa.make_install_token()}"):
        r = client.get(f"/?{query}")
        assert r.status_code == 200 and "set-cookie" not in r.headers


def test_wrong_code_and_off_mode_are_generic_400(client, pwa_env):
    expired = pwa.make_install_token(now=int(time.time()) - 25 * 3600)
    details = []
    for body in ({"code": "nope" * 10}, {"install": expired}, {}):
        r = client.post("/api/pwa/beta", json=body)
        assert r.status_code == 400 and "set-cookie" not in r.headers
        details.append(r.json()["detail"])
    pwa_env.setenv("PWA_ROLLOUT", "off")
    r = client.post("/api/pwa/beta", json={"code": CODE})
    assert r.status_code == 400 and "set-cookie" not in r.headers
    details.append(r.json()["detail"])
    assert set(details) == {GENERIC}
    assert client.post("/api/pwa/beta", json={"code": "x" * 201}).status_code == 422


def test_install_token_sets_cookie(client, pwa_env):
    r = client.post("/api/pwa/beta", json={"install": pwa.make_install_token()})
    assert r.status_code == 200 and r.json() == {"status": "on"}
    set_cookie = r.headers["set-cookie"].lower()
    assert f"{pwa.COOKIE_NAME}=v1." in set_cookie and "httponly" in set_cookie and "samesite=lax" in set_cookie
    assert f"max-age={pwa.COOKIE_MAX_AGE}" in set_cookie


def test_beta_off_clears_cookie(client, pwa_env):
    _opt_in(client)
    assert 'content="on"' in client.get("/").text
    r = client.post("/api/pwa/beta", json={"off": True})
    assert r.status_code == 200 and r.json() == {"status": "off"}
    assert 'content="off"' in client.get("/").text


def test_beta_rate_limit(client, pwa_env):
    for _ in range(10):
        assert client.post("/api/pwa/beta", json={"code": "wrong"}).status_code == 400
    assert client.post("/api/pwa/beta", json={"code": CODE}).status_code == 429


def test_manifest_gated_and_shaped(client, pwa_env):
    assert client.get("/manifest.webmanifest").status_code == 404  # testers, no cookie
    pwa_env.setenv("PWA_ROLLOUT", "off")
    assert client.get("/manifest.webmanifest").status_code == 404
    pwa_env.setenv("PWA_ROLLOUT", "testers")
    _opt_in(client)
    r = client.get("/manifest.webmanifest")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/manifest+json")
    assert r.headers["cache-control"] == "no-cache"
    assert CODE not in r.text
    m = json.loads(r.text)
    start = m.pop("start_url")
    assert start.startswith("/?source=pwa#pwa-install=")
    assert pwa.install_token_valid(start.split("#pwa-install=", 1)[1])
    assert m == {
        "id": "/", "scope": "/", "display": "standalone", "name": "Vasco AI", "short_name": "Vasco", "lang": "fr",
        "background_color": "#06060b", "theme_color": "#06060b",
        "icons": [
            {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
            {"src": "/static/icons/icon-maskable-512.png", "sizes": "512x512", "type": "image/png",
             "purpose": "maskable"},
        ],
    }
    pwa_env.setenv("PWA_ROLLOUT", "on")
    assert client.get("/manifest.webmanifest").json()["start_url"] == "/?source=pwa"


def test_sw_route(client, monkeypatch, tmp_path):
    from backend import main
    monkeypatch.setenv("PWA_ROLLOUT", "off")
    monkeypatch.setattr(main, "FRONTEND_SW", str(tmp_path / "missing.js"))
    assert client.get("/sw.js").status_code == 404
    sw = tmp_path / "sw.js"
    sw.write_text("self.x = 1;", encoding="utf-8")
    monkeypatch.setattr(main, "FRONTEND_SW", str(sw))
    r = client.get("/sw.js")
    assert r.status_code == 200 and r.text == "self.x = 1;"
    assert r.headers["content-type"].startswith("application/javascript")
    assert r.headers["cache-control"] == "no-cache"


def test_asset_urls_cover_tags_and_manifest():
    urls = pwa.asset_urls()
    assert "/static/icons/apple-touch-icon.png" in urls
    assert [u for u in urls if "splash-" in u] == [
        "/static/icons/splash-1170x2532.png", "/static/icons/splash-1125x2436.png",
        "/static/icons/splash-1179x2556.png", "/static/icons/splash-1290x2796.png",
        "/static/icons/splash-750x1334.png",
    ]
    assert {i["src"] for i in pwa.manifest("on")["icons"]} <= set(urls)


# ----------------------------- Icons and offline page -----------------------------
import re  # noqa: E402

PUBLIC = os.path.join(ROOT, "react-app", "public")
EXPECTED_ICONS = {
    "icon-192.png": (192, 192), "icon-512.png": (512, 512), "icon-maskable-512.png": (512, 512),
    "apple-touch-icon.png": (180, 180),
    "splash-1170x2532.png": (1170, 2532), "splash-1125x2436.png": (1125, 2436), "splash-1179x2556.png": (1179, 2556),
    "splash-1290x2796.png": (1290, 2796), "splash-750x1334.png": (750, 1334),
}


def test_pwa_icons_exist_with_exact_sizes():
    from PIL import Image
    for name, size in EXPECTED_ICONS.items():
        with Image.open(os.path.join(PUBLIC, "icons", name)) as img:
            assert img.size == size, name
            assert img.mode == "RGB", name


def test_offline_page_is_self_contained():
    html = open(os.path.join(PUBLIC, "offline.html"), encoding="utf-8").read()
    assert "Réessayer" in html and 'lang="fr"' in html
    for ref in re.findall(r'(?:src|href)="([^"]*)"', html):
        assert ref in ("/static/favicon.svg", "#"), ref
    assert "http://" not in html and "https://" not in html


# --- Task 4: built service worker -------------------------------------------------------------

import hashlib  # noqa: E402


def test_built_service_worker_is_stamped_and_assets_exist():
    frontend = os.path.join(ROOT, "frontend")
    sw_path = os.path.join(frontend, "sw.js")
    assert os.path.isfile(sw_path), "run `npm run build` in react-app"
    with open(sw_path, encoding="utf-8") as f:
        source = f.read()
    assert "__VASCO_BUILD_ID__" not in source
    build_id = re.search(r"BUILD_ID\s*=\s*'([^']*)'", source)
    assert build_id and re.fullmatch(r"[0-9a-f]{12}", build_id.group(1))
    # The id covers the page, the worker's own source and the offline page, so a change to any of them
    # (a worker-only fix included) gets a fresh cache. Line endings are normalised to LF so Windows and
    # Linux builds of the same commit agree.
    digest = hashlib.sha256()
    for part in (os.path.join(frontend, "index.html"),
                 os.path.join(ROOT, "react-app", "public", "sw.js"),
                 os.path.join(frontend, "offline.html")):
        with open(part, "rb") as f:
            digest.update(f.read().replace(b"\r", b""))
    assert build_id.group(1) == digest.hexdigest()[:12]
    precache = re.search(r"PRECACHE\s*=\s*\[(.*?)\]", source, re.S)
    assert precache
    urls = set(re.findall(r"'(/static/[^']+)'", precache.group(1))) | set(pwa.asset_urls())
    assert urls
    for url in urls:
        assert url.startswith("/static/"), url
        assert os.path.isfile(os.path.join(frontend, url[len("/static/"):])), url


def test_env_example_parses_cleanly():
    """Copying .env.example to .env must give empty values, never a comment glued onto a key."""
    from dotenv import dotenv_values
    values = dotenv_values(os.path.join(ROOT, ".env.example"))
    assert values.get("GITHUB_CLIENT_SECRET") == ""
    assert not any("#" in (v or "") for v in values.values()), "a comment was parsed as a value"


def test_manifest_link_sends_the_tester_cookie():
    """Browsers fetch <link rel="manifest"> without cookies unless crossorigin="use-credentials"; the manifest
    is gated by the tester cookie, so without it a tester's browser gets a 404 and cannot install the app."""
    tags = pwa.head_tags()
    assert '<link rel="manifest" href="/manifest.webmanifest" crossorigin="use-credentials">' in tags
