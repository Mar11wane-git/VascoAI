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
