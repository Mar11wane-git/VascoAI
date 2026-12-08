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
        if int(expiry) < _now(now):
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
        if int(exp) < _now(now):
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
