"""
Installable app (PWA) for testers, behind a rollout flag. See VascoAI-Mobile/MOBILE_ARCHITECTURE.md §5.

    PWA_ROLLOUT      off (default) | testers | on
    PWA_BETA_CODE    invite code given to testers (>= 32 characters)
    PWA_BETA_SECRET  HMAC key signing the tester cookie and the install tokens (>= 43 characters)

The beta only switches on the PWA files and interface: sign-in, data and every API keep their normal checks,
so the code, the cookie and the tokens are shareable invitations, not credentials. They are still signed,
short-lived and revocable (rotating PWA_BETA_SECRET revokes every cookie and token at once).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
from typing import Mapping, Optional

COOKIE_NAME = "vasco_pwa_beta"
COOKIE_MAX_AGE = 90 * 86400
INSTALL_TOKEN_TTL = 24 * 3600
CODE_MIN_LEN = 32
SECRET_MIN_LEN = 43
MODES = ("off", "testers", "on")

_warned: set = set()


def _code() -> str:
    return os.getenv("PWA_BETA_CODE", "").strip()


def _secret() -> str:
    return os.getenv("PWA_BETA_SECRET", "").strip()


def _warn_weak(name: str, minimum: int) -> None:
    if name not in _warned:
        _warned.add(name)
        print(f"[Vasco] PWA: {name} is missing or shorter than {minimum} characters; "
              f"PWA_ROLLOUT=testers is treated as off.")


def rollout_mode() -> str:
    """Read at each call, so a changed environment (or a test) takes effect at once."""
    mode = os.getenv("PWA_ROLLOUT", "off").strip().lower()
    if mode not in MODES:
        return "off"
    if mode == "testers":
        weak = False
        if len(_code()) < CODE_MIN_LEN:
            _warn_weak("PWA_BETA_CODE", CODE_MIN_LEN)
            weak = True
        if len(_secret()) < SECRET_MIN_LEN:
            _warn_weak("PWA_BETA_SECRET", SECRET_MIN_LEN)
            weak = True
        if weak:
            return "off"
    return mode


def code_matches(code: str) -> bool:
    expected = _code()
    return bool(code and expected) and hmac.compare_digest(code.encode(), expected.encode())


def _sign(message: str) -> str:
    digest = hmac.new(_secret().encode(), message.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _now(now: Optional[int]) -> int:
    return int(time.time()) if now is None else int(now)


def make_cookie_value(now: Optional[int] = None) -> str:
    expiry = _now(now) + COOKIE_MAX_AGE
    return f"v1.{expiry}.{_sign(f'beta|v1|{expiry}')}"


def cookie_valid(value: str, now: Optional[int] = None) -> bool:
    try:
        version, expiry, sig = (value or "").split(".")
        if version != "v1" or not _secret():
            return False
        if int(expiry) <= _now(now):
            return False
        return hmac.compare_digest(sig.encode(), _sign(f"beta|v1|{expiry}").encode())
    except (ValueError, UnicodeEncodeError):
        return False


def make_install_token(now: Optional[int] = None) -> str:
    exp = _now(now) + INSTALL_TOKEN_TTL
    nonce = secrets.token_urlsafe(9)
    return f"{exp}.{nonce}.{_sign(f'install|{exp}|{nonce}')}"


def install_token_valid(token: str, now: Optional[int] = None) -> bool:
    try:
        exp, nonce, sig = (token or "").split(".")
        if not nonce or not _secret():
            return False
        if int(exp) <= _now(now):
            return False
        return hmac.compare_digest(sig.encode(), _sign(f"install|{exp}|{nonce}").encode())
    except (ValueError, UnicodeEncodeError):
        return False


def enabled_for(cookies: Mapping[str, str]) -> bool:
    mode = rollout_mode()
    if mode == "on":
        return True
    if mode == "testers":
        return cookie_valid(cookies.get(COOKIE_NAME, ""))
    return False


# ----------------------------- Page head and manifest -----------------------------
# (CSS width, CSS height, device pixel ratio) of the iPhones that get a launch screen.
STARTUP_IMAGES = [(390, 844, 3), (375, 812, 3), (393, 852, 3), (430, 932, 3), (375, 667, 2)]
ICONS = [
    {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
    {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
    {"src": "/static/icons/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
]
APPLE_TOUCH_ICON = "/static/icons/apple-touch-icon.png"
THEME = "#06060b"


def _splash_url(w: int, h: int, dpr: int) -> str:
    return f"/static/icons/splash-{w * dpr}x{h * dpr}.png"


def head_tags() -> list:
    tags = [
        # use-credentials: browsers fetch the manifest without cookies otherwise, and it is gated by the tester cookie.
        '<link rel="manifest" href="/manifest.webmanifest" crossorigin="use-credentials">',
        f'<link rel="apple-touch-icon" href="{APPLE_TOUCH_ICON}">',
        '<meta name="apple-mobile-web-app-capable" content="yes">',
        '<meta name="mobile-web-app-capable" content="yes">',
        '<meta name="apple-mobile-web-app-title" content="Vasco">',
        # "black" until Phase 3 adds the safe areas (then black-translucent).
        '<meta name="apple-mobile-web-app-status-bar-style" content="black">',
    ]
    for w, h, dpr in STARTUP_IMAGES:
        media = (f"(device-width: {w}px) and (device-height: {h}px) and (-webkit-device-pixel-ratio: {dpr}) "
                 f"and (orientation: portrait)")
        tags.append(f'<link rel="apple-touch-startup-image" media="{media}" href="{_splash_url(w, h, dpr)}">')
    return tags


def inject_head(html: str, enabled: bool) -> str:
    """The flag meta always; the PWA tags only when the PWA is on for this request."""
    index = html.find("</head>")
    if index < 0:
        return html
    block = f'<meta name="vasco-pwa" content="{"on" if enabled else "off"}">'
    if enabled:
        block += "".join(head_tags())
    return html[:index] + block + html[index:]


def manifest(mode: str) -> dict:
    start = "/?source=pwa"
    if mode == "testers":  # the installed iOS app may not share Safari's cookies: it opts in on first launch
        start += f"#pwa-install={make_install_token()}"
    return {
        "id": "/", "start_url": start, "scope": "/", "display": "standalone",
        "name": "Vasco AI", "short_name": "Vasco", "lang": "fr",
        "background_color": THEME, "theme_color": THEME,
        "icons": [dict(icon) for icon in ICONS],
    }


def asset_urls() -> list:
    return [APPLE_TOUCH_ICON] + [_splash_url(*s) for s in STARTUP_IMAGES] + [i["src"] for i in ICONS]
