"""
Security helpers shared by the API:
  - password policy and Argon2id hashing (old PBKDF2 hashes still verify, then get upgraded)
  - session tokens are stored hashed (a database leak does not hand out live sessions)
  - rate limits kept in the database (serverless instances share them)
  - client IP, and redaction of secrets in messages sent to the browser
"""
import hashlib
import hmac
import os
import random
import re
import time
from typing import Any, Optional, Tuple

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from backend import db

# ----------------------------- Passwords -----------------------------
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128  # Argon2 cost grows with input: refuse huge passwords

_hasher = PasswordHasher()  # Argon2id, 64 MiB, t=3, p=4 (argon2-cffi defaults, RFC 9106 profile)

# Most used passwords (and local favourites). Checked lowercase, after removing spaces.
COMMON_PASSWORDS = {
    "12345678", "123456789", "1234567890", "12345678910", "123123123", "11111111", "00000000",
    "87654321", "11223344", "12341234", "1q2w3e4r", "1qaz2wsx", "qwerty123", "qwertyuiop", "azertyuiop",
    "azerty123", "azerty1234", "password", "password1", "password123", "passw0rd", "motdepasse",
    "motdepasse1", "motdepasse123", "iloveyou", "iloveyou1", "sunshine", "princess", "football",
    "baseball", "welcome1", "welcome123", "admin123", "administrator", "letmein1", "trustno1",
    "superman", "starwars", "dragon123", "monkey123", "abc12345", "abcd1234", "abcdefgh", "qwerty12",
    "maroc123", "morocco123", "maroc2024", "maroc2025", "casablanca", "marrakech", "bismillah",
    "vasco123", "vasco1234", "vascoai123", "changeme", "secret123", "test1234", "testtest",
}


def check_password_policy(password: str, email: str = "", name: str = "") -> None:
    """Raises ValueError (message shown to the user) when the password is too weak."""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Le mot de passe doit contenir au moins {MIN_PASSWORD_LENGTH} caractères.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValueError(f"Le mot de passe ne doit pas dépasser {MAX_PASSWORD_LENGTH} caractères.")
    flat = re.sub(r"\s+", "", password.lower())
    if flat in COMMON_PASSWORDS or len(set(flat)) <= 2:
        raise ValueError("Ce mot de passe est trop courant. Choisissez-en un plus difficile à deviner.")
    local = (email or "").split("@")[0].lower()
    for word in (local, (email or "").lower(), (name or "").strip().lower().replace(" ", "")):
        if len(word) >= 4 and (flat == word or flat.startswith(word) and len(flat) - len(word) < 4):
            raise ValueError("Le mot de passe ne doit pas reprendre votre nom ou votre e-mail.")
    if flat.isdigit() and len(flat) < 12:
        raise ValueError("Un mot de passe uniquement en chiffres doit faire au moins 12 caractères.")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def _legacy_pbkdf2(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()


def verify_password_hash(stored: str, salt: str, password: str) -> Tuple[bool, bool]:
    """(matches, needs_rehash). Accepts Argon2id hashes and the older PBKDF2 ones."""
    if not stored or len(password) > MAX_PASSWORD_LENGTH:
        return False, False
    if stored.startswith("$argon2"):
        try:
            _hasher.verify(stored, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False, False
        return True, _hasher.check_needs_rehash(stored)
    ok = hmac.compare_digest(_legacy_pbkdf2(password, salt or ""), stored)
    return ok, ok  # a correct legacy password is upgraded to Argon2id right away


# ----------------------------- Session tokens -----------------------------
def hash_token(token: str) -> str:
    """What the sessions table stores instead of the token itself."""
    return hashlib.sha256(("vasco-session:" + token).encode("utf-8")).hexdigest()


# ----------------------------- Rate limiting -----------------------------
class RateLimited(Exception):
    def __init__(self, retry_after: int, prefix: str = "Trop de requêtes."):
        self.retry_after = max(1, int(retry_after))
        minutes = (self.retry_after + 59) // 60
        wait = f"{self.retry_after} s" if self.retry_after < 120 else f"{minutes} min"
        super().__init__(f"{prefix} Réessayez dans {wait}.")


def _window(window_s: int) -> Tuple[int, int]:
    now = int(time.time())
    start = now - now % window_s
    return start, start + window_s


def _key(name: str, ident: str, window_s: int) -> Tuple[str, int]:
    start, end = _window(window_s)
    digest = hashlib.sha256(ident.encode("utf-8")).hexdigest()[:32]  # emails/IPs are not stored as such
    return f"{name}:{digest}:{start}", end


def _add(name: str, ident: str, window_s: int, amount: int) -> Tuple[int, int]:
    """Adds `amount` to the counter of the current window; (new total, window end)."""
    key, end = _key(name, ident, window_s)
    if db.is_postgres():
        row = db.query_one(
            "INSERT INTO rate_limits (k, hits, expires_at) VALUES (%s, %s, %s) "
            "ON CONFLICT (k) DO UPDATE SET hits = rate_limits.hits + EXCLUDED.hits RETURNING hits",
            (key, amount, end),
        )
    else:
        # The new total must come from this statement itself: a separate SELECT would also see increments made
        # by concurrent requests in between, and refuse requests that are within the limit. LAST_INSERT_ID(x)
        # keeps x for this connection only, so it is exactly this request's total.
        def add(cur) -> int:
            affected = db._run(
                cur,
                "INSERT INTO rate_limits (k, hits, expires_at) VALUES (%s, %s, %s) "
                "ON DUPLICATE KEY UPDATE hits = LAST_INSERT_ID(hits + VALUES(hits))",
                (key, amount, end),
            )
            if affected == 1:  # a new row: the counter is just this amount
                return amount
            db._run(cur, "SELECT LAST_INSERT_ID() AS hits")
            return int(cur.fetchall()[0]["hits"])

        db.ensure_initialized()
        row = {"hits": db._with_retry(add)}
    if random.random() < 0.02:  # occasional cleanup of finished windows
        db.execute("DELETE FROM rate_limits WHERE expires_at < %s", (int(time.time()) - 60,))
    return (int(row["hits"]) if row else amount), end


def hit(name: str, ident: str, limit: int, window_s: int) -> int:
    """Counts one request; raises RateLimited once `limit` is exceeded in the current window."""
    hits, end = _add(name, ident, window_s, 1)
    if hits > limit:
        raise RateLimited(end - int(time.time()))
    return hits


def consume(name: str, ident: str, limit: int, window_s: int, amount: int = 1) -> bool:
    """Takes `amount` from a budget (e.g. tool calls per day). False, and nothing taken, when it would go over."""
    hits, _ = _add(name, ident, window_s, amount)
    if hits > limit:
        _add(name, ident, window_s, -amount)  # give it back: a refused call costs nothing
        return False
    return True


def count(name: str, ident: str, window_s: int) -> int:
    key, _ = _key(name, ident, window_s)
    row = db.query_one("SELECT hits FROM rate_limits WHERE k=%s", (key,))
    return int(row["hits"]) if row else 0


def remaining_window(window_s: int) -> int:
    return _window(window_s)[1] - int(time.time())


def reset(name: str, ident: str, window_s: int) -> None:
    key, _ = _key(name, ident, window_s)
    db.execute("DELETE FROM rate_limits WHERE k=%s", (key,))


# ----------------------------- Requests -----------------------------
def behind_trusted_proxy() -> bool:
    """Vercel overwrites X-Forwarded-For with the real client IP; elsewhere it can be forged."""
    return bool(os.getenv("VERCEL")) or os.getenv("TRUST_PROXY", "").lower() in ("1", "true", "yes")


def client_ip(headers: Any, peer: Optional[str]) -> str:
    if behind_trusted_proxy():
        forwarded = (headers.get("x-forwarded-for") or "").split(",")[0].strip()
        if forwarded:
            return forwarded
        real = (headers.get("x-real-ip") or "").strip()
        if real:
            return real
    return peer or "unknown"


# ----------------------------- Secrets in messages -----------------------------
SECRET_ENV_KEYS = (
    "GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "OPENROUTER_API_KEY",
    "POLLINATIONS_API_KEY", "GOOGLE_CLIENT_SECRET", "GITHUB_CLIENT_SECRET", "MYSQL_PASSWORD",
    "VASCO_DATABASE_URL", "DATABASE_URL", "POSTGRES_URL", "IMAGE_SIGNING_SECRET", "PWA_BETA_CODE", "PWA_BETA_SECRET",
)
_KEY_PARAM_RE = re.compile(r"([?&](?:key|api_key|apikey|access_token|token)=)[^&\s\"']+", re.I)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{12,}", re.I)
# Well-known API key shapes, for keys that are not in this server's environment (e.g. one a user pasted, or
# quoted back by a provider): Anthropic/OpenAI/OpenRouter/DeepSeek "sk-…", Google "AIza…", GitHub tokens.
_KEY_SHAPE_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_\-]{20,}|AIza[0-9A-Za-z_\-]{30,}|gh[pousr]_[A-Za-z0-9]{30,}"
                           r"|github_pat_[A-Za-z0-9_]{30,})")


def redact(text: Any) -> str:
    """Removes configured secrets, well-known API key shapes and key=... URL parameters from a message
    before it leaves the server (logs, errors shown to users, the error_events table)."""
    out = str(text or "")
    for name in SECRET_ENV_KEYS:
        val = (os.getenv(name) or "").strip()
        if len(val) >= 8:
            out = out.replace(val, "***")
    out = _KEY_SHAPE_RE.sub("***", out)
    out = _KEY_PARAM_RE.sub(r"\1***", out)
    return _BEARER_RE.sub(r"\1***", out)
