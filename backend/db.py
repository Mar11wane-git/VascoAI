"""Storage for Vasco: users, sessions, profiles, preferences, usage stats and activity.

MySQL locally (database "Vasco"); PostgreSQL when a postgres:// DATABASE_URL is set
(e.g. the free Neon database Vercel provisions). Queries are written for MySQL and
translated for PostgreSQL by `_pg_sql`."""
import contextlib
import json
import os
import queue
import re
import ssl
import threading
import time
import urllib.parse
from datetime import date, datetime
from typing import Any, Dict, Iterator, List, Optional

import pymysql
from pymysql.cursors import DictCursor
from dotenv import load_dotenv

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # only needed with a PostgreSQL DATABASE_URL
    psycopg = None

ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
LEGACY_JSON_DB = os.path.join(os.path.dirname(__file__), "users_db.json")
load_dotenv(ENV_PATH)


class DatabaseError(RuntimeError):
    pass


DRIVER_ERRORS: tuple = (pymysql.MySQLError,) + ((psycopg.Error,) if psycopg else ())


def _pg_url() -> str:
    """A PostgreSQL URL from VASCO_DATABASE_URL / DATABASE_URL / POSTGRES_URL, unless MySQL is configured explicitly.
    VASCO_DATABASE_URL comes first so one environment (e.g. Vercel Preview) can use its own database without
    touching DATABASE_URL / POSTGRES_URL, which a hosting integration manages for every environment."""
    if (os.getenv("MYSQL_URL") or os.getenv("MYSQL_HOST") or "").strip():
        return ""
    for name in ("VASCO_DATABASE_URL", "DATABASE_URL", "POSTGRES_URL"):
        url = (os.getenv(name) or "").strip()
        if url.startswith(("postgres://", "postgresql://")):
            return url
    return ""


def is_postgres() -> bool:
    return bool(_pg_url())


def describe() -> str:
    """Where the data lives, without credentials (for logs)."""
    if is_postgres():
        u = urllib.parse.urlparse(_pg_url())
        return f"PostgreSQL {u.hostname}{u.path}"
    cfg = _config()
    return f"MySQL {cfg['user']}@{cfg['host']}:{cfg['port']}/{cfg['database']}"


def _pg_conninfo() -> str:
    """Hosted PostgreSQL URLs ask for sslmode=require, which encrypts without checking the
    server certificate: upgrade it to full verification against the public CA bundle."""
    url = _pg_url()
    u = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(u.query)
    mode = (qs.get("sslmode") or [""])[-1]
    if u.hostname not in ("localhost", "127.0.0.1", "::1") and mode in ("", "prefer", "require"):
        import certifi
        qs["sslmode"] = ["verify-full"]
        qs.setdefault("sslrootcert", [certifi.where()])
        url = urllib.parse.urlunparse(u._replace(query=urllib.parse.urlencode(qs, doseq=True)))
    return url


_INTERVAL_RE = re.compile(r"INTERVAL\s+(%s|\d+)\s+(MINUTE|HOUR|DAY)\b", re.I)


def _pg_sql(sql: str) -> str:
    """Translates the MySQL dialect used in this app to PostgreSQL."""
    sql = sql.replace("`", '"')
    sql = _INTERVAL_RE.sub(lambda m: f"({m.group(1)} * INTERVAL '1 {m.group(2).lower()}')", sql)
    if re.match(r"\s*INSERT\s+IGNORE\s+INTO", sql, re.I):
        sql = re.sub(r"INSERT\s+IGNORE\s+INTO", "INSERT INTO", sql, count=1, flags=re.I).rstrip()
        sql += " ON CONFLICT DO NOTHING"
    return sql


def _run(cur: Any, sql: str, params: Any = None) -> int:
    """Executes one statement on either driver; returns the affected row count."""
    if psycopg is not None and isinstance(cur, psycopg.Cursor):
        cur.execute(_pg_sql(sql), params)
        return max(cur.rowcount, 0)
    return cur.execute(sql, params)


def _config() -> Dict[str, Any]:
    # Hosted MySQL services (Railway, Aiven…) give a single URL: mysql://user:password@host:port/database
    ssl_mode = os.getenv("MYSQL_SSL_MODE", "").strip().upper()
    url = (os.getenv("MYSQL_URL") or "").strip()
    if url:
        u = urllib.parse.urlparse(url)
        qs = {k.lower(): v[-1] for k, v in urllib.parse.parse_qs(u.query).items()}
        ssl_mode = ssl_mode or (qs.get("ssl-mode") or qs.get("sslmode") or "").upper()
        if not ssl_mode and qs.get("ssl", "").lower() in ("true", "1"):
            ssl_mode = "VERIFY_IDENTITY"
        return {
            "host": u.hostname or "127.0.0.1",
            "port": u.port or 3306,
            "user": urllib.parse.unquote(u.username or "root"),
            "password": urllib.parse.unquote(u.password or ""),
            "database": (u.path or "/").lstrip("/") or os.getenv("MYSQL_DATABASE", "Vasco").strip(),
            "ssl_mode": ssl_mode,
        }
    return {
        "host": os.getenv("MYSQL_HOST", "127.0.0.1").strip(),
        "port": int(os.getenv("MYSQL_PORT", "3306").strip() or 3306),
        "user": os.getenv("MYSQL_USER", "root").strip(),
        "password": os.getenv("MYSQL_PASSWORD", ""),  # from .env / the host, never a default in the code
        "database": os.getenv("MYSQL_DATABASE", "Vasco").strip(),
        "ssl_mode": ssl_mode,
    }


def _ssl_context(mode: str) -> Optional[ssl.SSLContext]:
    """Encrypted connection for hosted MySQL (any ssl-mode other than DISABLED/PREFERRED).
    The server certificate is always verified: against MYSQL_SSL_CA (the provider's CA, PEM text)
    when given, otherwise against the system's trusted authorities."""
    if mode in ("", "DISABLED", "PREFERRED"):
        return None
    ca_pem = os.getenv("MYSQL_SSL_CA", "").strip().replace("\\n", "\n")
    ctx = ssl.create_default_context(cadata=ca_pem or None)
    if mode in ("REQUIRED", "VERIFY_CA") and ca_pem:
        # Provider CAs (e.g. Aiven) sign certificates whose names may not match the host alias.
        ctx.check_hostname = False
    return ctx


STATEMENT_TIMEOUT_S = 30  # no query may hang a request forever


def _connect(with_db: bool = True) -> Any:
    if is_postgres():
        if psycopg is None:
            raise DatabaseError("DATABASE_URL PostgreSQL configurée mais le paquet psycopg n'est pas installé.")
        conninfo = _pg_conninfo()
        pooled = "-pooler" in (urllib.parse.urlparse(conninfo).hostname or "")
        try:
            # Behind PgBouncer (Neon "-pooler" hosts, transaction mode) server connections change between
            # transactions: no server-side prepared statements, no session settings.
            conn = psycopg.connect(conninfo, row_factory=dict_row, autocommit=True, connect_timeout=8,
                                   prepare_threshold=None if pooled else 5)
            if not pooled:
                conn.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_S * 1000}")
            return conn
        except psycopg.Error as e:
            raise DatabaseError(f"Connexion PostgreSQL impossible ({describe()}) : {e}") from e
    cfg = _config()
    kwargs = dict(
        ssl=_ssl_context(cfg["ssl_mode"]),
        host=cfg["host"],
        port=cfg["port"],
        user=cfg["user"],
        password=cfg["password"],
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=True,
        connect_timeout=8,
        read_timeout=STATEMENT_TIMEOUT_S,
        write_timeout=STATEMENT_TIMEOUT_S,
    )
    if with_db:
        kwargs["database"] = cfg["database"]
    try:
        return pymysql.connect(**kwargs)
    except pymysql.MySQLError as e:
        raise DatabaseError(
            f"Connexion MySQL impossible ({cfg['user']}@{cfg['host']}:{cfg['port']}/{cfg['database']}) : {e}"
        ) from e


# ---------------------------------------------------------------------------
# Connection pool. Opening a connection costs ~300 ms (more with TLS), so connections are reused:
# - a connection idle for more than IDLE_CHECK_S is pinged before reuse (hosted servers drop idle ones),
#   a recently used one is not (no extra round trip on every query);
# - connections are recycled after MAX_LIFETIME_S;
# - a query that fails because a reused connection had died is retried once on a new connection.
# ---------------------------------------------------------------------------
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


POOL_MAX = _env_int("DB_POOL_SIZE", 10)
POOL_WAIT_S = 15        # longest wait for a free connection before giving up (503)
IDLE_CHECK_S = 30
MAX_LIFETIME_S = 30 * 60
_pool: "queue.LifoQueue[tuple]" = queue.LifoQueue()  # (connection, created_at, last_used_at)
# At most POOL_MAX connections exist at once. Past that, a request waits a few milliseconds for one to come
# back instead of opening (and then closing) an extra one: opening costs far more (TLS, authentication) than
# any query here, and under load the churn of short-lived extra connections made every request slow.
_slots = threading.BoundedSemaphore(POOL_MAX)
_stats = {"opened": 0, "reused": 0, "recycled": 0, "dead": 0, "retried": 0, "waited": 0}


def _alive(conn: Any) -> bool:
    try:
        if psycopg is not None and isinstance(conn, psycopg.Connection):
            if conn.closed or conn.broken:
                return False
            conn.execute("SELECT 1")
        else:
            conn.ping()  # a dead connection fails here and the caller opens a new one
        return True
    except DRIVER_ERRORS:
        return False


def _close(conn: Any) -> None:
    with contextlib.suppress(Exception):
        conn.close()


def _checkout(fresh: bool) -> tuple:
    now = time.monotonic()
    while not fresh:
        try:
            conn, created, last_used = _pool.get_nowait()
        except queue.Empty:
            break
        if now - created > MAX_LIFETIME_S:
            _stats["recycled"] += 1
            _close(conn)
        elif now - last_used > IDLE_CHECK_S and not _alive(conn):
            _stats["dead"] += 1
            _close(conn)
        else:
            _stats["reused"] += 1
            return conn, created
    _stats["opened"] += 1
    return _connect(), now


def pool_stats() -> Dict[str, int]:
    """size = idle connections kept; waited = requests that had to wait for a free connection."""
    return {"size": _pool.qsize(), "max": POOL_MAX, **_stats}


def _connection_lost(error: BaseException) -> bool:
    """The connection was already gone before the statement ran (safe to retry it on a new one)."""
    if isinstance(error, pymysql.err.InterfaceError):
        return True
    if isinstance(error, pymysql.err.OperationalError):
        return bool(error.args) and error.args[0] in (2006, 2055)  # server has gone away / lost at handshake
    if psycopg is not None and isinstance(error, psycopg.OperationalError):
        msg = str(error).lower()
        return "closed" in msg or "terminat" in msg or "server closed the connection" in msg
    return False


def _acquire_slot() -> None:
    if _slots.acquire(blocking=False):
        return
    _stats["waited"] += 1
    if not _slots.acquire(timeout=POOL_WAIT_S):
        raise DatabaseError(f"Toutes les connexions ({POOL_MAX}) sont occupées depuis {POOL_WAIT_S} s.")


@contextlib.contextmanager
def connection(fresh: bool = False) -> Iterator[Any]:
    """A pooled connection for the duration of the block. Don't open a second one inside the block:
    with every slot taken that would wait on itself (it would fail after POOL_WAIT_S, not hang)."""
    _acquire_slot()
    try:
        conn, created = _checkout(fresh)
    except BaseException:
        _slots.release()
        raise
    reusable = True
    try:
        yield conn
    except DRIVER_ERRORS as e:
        reusable = False
        raise DatabaseError(f"Erreur base de données : {e}") from e
    finally:
        try:
            if reusable and not getattr(conn, "closed", False):
                _pool.put((conn, created, time.monotonic()))
            else:
                _close(conn)
        finally:
            _slots.release()


def is_duplicate(error: BaseException) -> bool:
    """A DatabaseError caused by a UNIQUE / PRIMARY KEY conflict (e.g. two sign-ups racing on one e-mail)."""
    cause = error.__cause__ if isinstance(error, DatabaseError) else error
    if isinstance(cause, pymysql.err.IntegrityError):
        return bool(cause.args) and cause.args[0] == 1062
    return psycopg is not None and isinstance(cause, psycopg.errors.UniqueViolation)


def _with_retry(fn):
    """Runs fn(cursor); retried once on a new connection if a pooled one turns out to be dead."""
    for attempt in (0, 1):
        try:
            with connection(fresh=attempt == 1) as conn, conn.cursor() as cur:
                return fn(cur)
        except DatabaseError as e:
            if attempt == 0 and e.__cause__ is not None and _connection_lost(e.__cause__):
                _stats["retried"] += 1
                continue
            raise


_init_lock = threading.Lock()
_initialized = False


def ensure_initialized() -> None:
    """Creates the schema once per process (serverless hosts may skip the startup hook)."""
    global _initialized
    if _initialized:
        return
    with _init_lock:
        if not _initialized:
            init_db()


def query(sql: str, params: Any = None) -> List[Dict[str, Any]]:
    ensure_initialized()

    def run(cur):
        _run(cur, sql, params)
        return list(cur.fetchall())
    return _with_retry(run)


def query_one(sql: str, params: Any = None) -> Optional[Dict[str, Any]]:
    rows = query(sql, params)
    return rows[0] if rows else None


def execute(sql: str, params: Any = None) -> int:
    ensure_initialized()
    return _with_retry(lambda cur: _run(cur, sql, params))


class OAuthStateStore:
    """Finished OAuth sign-ins, keyed by the popup's state id. Kept in the database so that any
    server instance (several run in parallel on serverless hosts) can answer the polling."""

    def __setitem__(self, state: str, value: Dict[str, Any]) -> None:
        params = (state[:120], json.dumps(value, ensure_ascii=False))
        if is_postgres():
            execute(
                "INSERT INTO oauth_states (state, payload) VALUES (%s, %s) "
                "ON CONFLICT (state) DO UPDATE SET payload=EXCLUDED.payload, created_at=NOW()",
                params,
            )
        else:
            execute("REPLACE INTO oauth_states (state, payload) VALUES (%s, %s)", params)
        execute("DELETE FROM oauth_states WHERE created_at < NOW() - INTERVAL 15 MINUTE")

    def get(self, state: str) -> Optional[Dict[str, Any]]:
        row = query_one("SELECT payload FROM oauth_states WHERE state=%s", (state[:120],))
        return json.loads(row["payload"]) if row else None


def to_ts(value: Any) -> Optional[int]:
    """DATETIME -> unix timestamp (seconds)."""
    if isinstance(value, datetime):
        return int(value.timestamp())
    return None


def to_iso_date(value: Any) -> str:
    if isinstance(value, (date, datetime)):
        return value.strftime("%Y-%m-%d")
    return ""


SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS users (
        id              VARCHAR(32)  NOT NULL PRIMARY KEY,
        email           VARCHAR(255) NOT NULL UNIQUE,
        name            VARCHAR(120) NOT NULL,
        username        VARCHAR(80)  NOT NULL DEFAULT '',
        provider        VARCHAR(20)  NOT NULL DEFAULT 'email',
        provider_uid    VARCHAR(64)  NOT NULL DEFAULT '',
        avatar          MEDIUMTEXT   NULL,
        salt            VARCHAR(64)  NOT NULL DEFAULT '',
        password_hash   VARCHAR(128) NOT NULL DEFAULT '',
        created_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        last_login_at   DATETIME     NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        token           VARCHAR(64)  NOT NULL PRIMARY KEY,
        user_id         VARCHAR(32)  NOT NULL,
        user_agent      VARCHAR(255) NOT NULL DEFAULT '',
        ip_address      VARCHAR(64)  NOT NULL DEFAULT '',
        login_method    VARCHAR(20)  NOT NULL DEFAULT 'email',
        created_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
        last_seen_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_sessions_user (user_id),
        CONSTRAINT fk_sessions_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS user_profiles (
        user_id         VARCHAR(32)  NOT NULL PRIMARY KEY,
        first_name      VARCHAR(80)  NOT NULL DEFAULT '',
        last_name       VARCHAR(80)  NOT NULL DEFAULT '',
        headline        VARCHAR(140) NOT NULL DEFAULT '',
        bio             TEXT         NULL,
        phone           VARCHAR(32)  NOT NULL DEFAULT '',
        birth_date      DATE         NULL,
        gender          VARCHAR(20)  NOT NULL DEFAULT '',
        country         VARCHAR(80)  NOT NULL DEFAULT '',
        city            VARCHAR(80)  NOT NULL DEFAULT '',
        job_title       VARCHAR(120) NOT NULL DEFAULT '',
        company         VARCHAR(120) NOT NULL DEFAULT '',
        website         VARCHAR(255) NOT NULL DEFAULT '',
        github          VARCHAR(80)  NOT NULL DEFAULT '',
        linkedin        VARCHAR(255) NOT NULL DEFAULT '',
        twitter         VARCHAR(80)  NOT NULL DEFAULT '',
        interests       JSON         NULL,
        cover_theme     VARCHAR(20)  NOT NULL DEFAULT 'nebula',
        language        VARCHAR(10)  NOT NULL DEFAULT 'fr',
        timezone        VARCHAR(64)  NOT NULL DEFAULT 'Africa/Casablanca',
        pref_theme      VARCHAR(10)  NOT NULL DEFAULT 'dark',
        pref_voice      VARCHAR(10)  NOT NULL DEFAULT 'male',
        pref_auto_tts   TINYINT(1)   NOT NULL DEFAULT 0,
        pref_web_search TINYINT(1)   NOT NULL DEFAULT 1,
        system_prompt   TEXT         NULL,
        updated_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        CONSTRAINT fk_profiles_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS user_stats (
        user_id          VARCHAR(32) NOT NULL PRIMARY KEY,
        messages_sent    INT         NOT NULL DEFAULT 0,
        tool_calls       INT         NOT NULL DEFAULT 0,
        voice_turns      INT         NOT NULL DEFAULT 0,
        files_uploaded   INT         NOT NULL DEFAULT 0,
        images_generated INT         NOT NULL DEFAULT 0,
        last_active_at   DATETIME    NULL,
        CONSTRAINT fk_stats_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS user_daily_usage (
        user_id   VARCHAR(32) NOT NULL,
        day       DATE        NOT NULL,
        messages  INT         NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, day),
        CONSTRAINT fk_usage_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS oauth_states (
        state       VARCHAR(120) NOT NULL PRIMARY KEY,
        payload     TEXT         NOT NULL,
        created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS user_activity (
        id          BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,
        user_id     VARCHAR(32)  NOT NULL,
        kind        VARCHAR(30)  NOT NULL,
        label       VARCHAR(255) NOT NULL DEFAULT '',
        ip_address  VARCHAR(64)  NOT NULL DEFAULT '',
        created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_activity_user (user_id, created_at),
        CONSTRAINT fk_activity_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS conversations (
        user_id     VARCHAR(32)  NOT NULL,
        id          VARCHAR(64)  NOT NULL,
        title       VARCHAR(200) NOT NULL DEFAULT '',
        data        MEDIUMTEXT   NULL,
        created_ms  BIGINT       NOT NULL DEFAULT 0,
        updated_ms  BIGINT       NOT NULL DEFAULT 0,
        deleted     TINYINT(1)   NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, id),
        INDEX idx_conversations_updated (user_id, updated_ms),
        CONSTRAINT fk_conversations_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS rate_limits (
        k           VARCHAR(191) NOT NULL PRIMARY KEY,
        hits        INT          NOT NULL DEFAULT 0,
        expires_at  BIGINT       NOT NULL,
        INDEX idx_rate_limits_expiry (expires_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_runs (
        id                VARCHAR(32)   NOT NULL PRIMARY KEY,
        user_id           VARCHAR(32)   NOT NULL,
        source            VARCHAR(16)   NOT NULL DEFAULT 'chat',
        provider          VARCHAR(32)   NOT NULL DEFAULT '',
        model             VARCHAR(120)  NOT NULL DEFAULT '',
        status            VARCHAR(16)   NOT NULL DEFAULT 'running',
        cancel_requested  TINYINT(1)    NOT NULL DEFAULT 0,
        started_at        DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP,
        finished_at       DATETIME      NULL,
        duration_ms       INT           NOT NULL DEFAULT 0,
        steps             INT           NOT NULL DEFAULT 0,
        tool_calls        INT           NOT NULL DEFAULT 0,
        tools_used        VARCHAR(500)  NOT NULL DEFAULT '',
        input_tokens      INT           NOT NULL DEFAULT 0,
        output_tokens     INT           NOT NULL DEFAULT 0,
        cost_usd          DECIMAL(12,6) NULL,
        error_code        VARCHAR(32)   NOT NULL DEFAULT '',
        error             VARCHAR(500)  NOT NULL DEFAULT '',
        INDEX idx_agent_runs_user (user_id, started_at),
        INDEX idx_agent_runs_started (started_at),
        CONSTRAINT fk_agent_runs_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
]


PG_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS users (
        id              VARCHAR(32)  NOT NULL PRIMARY KEY,
        email           VARCHAR(255) NOT NULL UNIQUE,
        name            VARCHAR(120) NOT NULL,
        username        VARCHAR(80)  NOT NULL DEFAULT '',
        provider        VARCHAR(20)  NOT NULL DEFAULT 'email',
        provider_uid    VARCHAR(64)  NOT NULL DEFAULT '',
        avatar          TEXT         NULL,
        salt            VARCHAR(64)  NOT NULL DEFAULT '',
        password_hash   VARCHAR(128) NOT NULL DEFAULT '',
        created_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
        last_login_at   TIMESTAMP    NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        token           VARCHAR(64)  NOT NULL PRIMARY KEY,
        user_id         VARCHAR(32)  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        user_agent      VARCHAR(255) NOT NULL DEFAULT '',
        ip_address      VARCHAR(64)  NOT NULL DEFAULT '',
        login_method    VARCHAR(20)  NOT NULL DEFAULT 'email',
        created_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
        last_seen_at    TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions (user_id)",
    """
    CREATE TABLE IF NOT EXISTS user_profiles (
        user_id         VARCHAR(32)  NOT NULL PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        first_name      VARCHAR(80)  NOT NULL DEFAULT '',
        last_name       VARCHAR(80)  NOT NULL DEFAULT '',
        headline        VARCHAR(140) NOT NULL DEFAULT '',
        bio             TEXT         NULL,
        phone           VARCHAR(32)  NOT NULL DEFAULT '',
        birth_date      DATE         NULL,
        gender          VARCHAR(20)  NOT NULL DEFAULT '',
        country         VARCHAR(80)  NOT NULL DEFAULT '',
        city            VARCHAR(80)  NOT NULL DEFAULT '',
        job_title       VARCHAR(120) NOT NULL DEFAULT '',
        company         VARCHAR(120) NOT NULL DEFAULT '',
        website         VARCHAR(255) NOT NULL DEFAULT '',
        github          VARCHAR(80)  NOT NULL DEFAULT '',
        linkedin        VARCHAR(255) NOT NULL DEFAULT '',
        twitter         VARCHAR(80)  NOT NULL DEFAULT '',
        interests       TEXT         NULL,
        cover_theme     VARCHAR(20)  NOT NULL DEFAULT 'nebula',
        language        VARCHAR(10)  NOT NULL DEFAULT 'fr',
        timezone        VARCHAR(64)  NOT NULL DEFAULT 'Africa/Casablanca',
        pref_theme      VARCHAR(10)  NOT NULL DEFAULT 'dark',
        pref_voice      VARCHAR(10)  NOT NULL DEFAULT 'male',
        pref_auto_tts   SMALLINT     NOT NULL DEFAULT 0,
        pref_web_search SMALLINT     NOT NULL DEFAULT 1,
        system_prompt   TEXT         NULL,
        updated_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_stats (
        user_id          VARCHAR(32) NOT NULL PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        messages_sent    INT         NOT NULL DEFAULT 0,
        tool_calls       INT         NOT NULL DEFAULT 0,
        voice_turns      INT         NOT NULL DEFAULT 0,
        files_uploaded   INT         NOT NULL DEFAULT 0,
        images_generated INT         NOT NULL DEFAULT 0,
        last_active_at   TIMESTAMP   NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_daily_usage (
        user_id   VARCHAR(32) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        day       DATE        NOT NULL,
        messages  INT         NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, day)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS oauth_states (
        state       VARCHAR(120) NOT NULL PRIMARY KEY,
        payload     TEXT         NOT NULL,
        created_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_activity (
        id          BIGSERIAL    PRIMARY KEY,
        user_id     VARCHAR(32)  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        kind        VARCHAR(30)  NOT NULL,
        label       VARCHAR(255) NOT NULL DEFAULT '',
        ip_address  VARCHAR(64)  NOT NULL DEFAULT '',
        created_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_activity_user ON user_activity (user_id, created_at)",
    """
    CREATE TABLE IF NOT EXISTS conversations (
        user_id     VARCHAR(32)  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        id          VARCHAR(64)  NOT NULL,
        title       VARCHAR(200) NOT NULL DEFAULT '',
        data        TEXT         NULL,
        created_ms  BIGINT       NOT NULL DEFAULT 0,
        updated_ms  BIGINT       NOT NULL DEFAULT 0,
        deleted     SMALLINT     NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_conversations_updated ON conversations (user_id, updated_ms)",
    """
    CREATE TABLE IF NOT EXISTS rate_limits (
        k           VARCHAR(191) NOT NULL PRIMARY KEY,
        hits        INT          NOT NULL DEFAULT 0,
        expires_at  BIGINT       NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_rate_limits_expiry ON rate_limits (expires_at)",
    """
    CREATE TABLE IF NOT EXISTS agent_runs (
        id                VARCHAR(32)   NOT NULL PRIMARY KEY,
        user_id           VARCHAR(32)   NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        source            VARCHAR(16)   NOT NULL DEFAULT 'chat',
        provider          VARCHAR(32)   NOT NULL DEFAULT '',
        model             VARCHAR(120)  NOT NULL DEFAULT '',
        status            VARCHAR(16)   NOT NULL DEFAULT 'running',
        cancel_requested  SMALLINT     NOT NULL DEFAULT 0,
        started_at        TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP,
        finished_at       TIMESTAMP     NULL,
        duration_ms       INTEGER       NOT NULL DEFAULT 0,
        steps             INTEGER       NOT NULL DEFAULT 0,
        tool_calls        INTEGER       NOT NULL DEFAULT 0,
        tools_used        VARCHAR(500)  NOT NULL DEFAULT '',
        input_tokens      INTEGER       NOT NULL DEFAULT 0,
        output_tokens     INTEGER       NOT NULL DEFAULT 0,
        cost_usd          NUMERIC(12,6) NULL,
        error_code        VARCHAR(32)   NOT NULL DEFAULT '',
        error             VARCHAR(500)  NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_user ON agent_runs (user_id, started_at)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_started ON agent_runs (started_at)",
]


def _migrate_legacy_json() -> int:
    """Imports accounts and sessions from the old users_db.json, then renames the file so it runs once."""
    if not os.path.exists(LEGACY_JSON_DB):
        return 0
    try:
        with open(LEGACY_JSON_DB, "r", encoding="utf-8") as f:
            legacy = json.load(f)
    except Exception:
        return 0
    imported = 0
    with connection() as conn, conn.cursor() as cur:
        for u in (legacy.get("users") or {}).values():
            if not u.get("id") or not u.get("email"):
                continue
            created = datetime.fromtimestamp(int(u.get("created_at") or time.time()))
            imported += _run(
                cur,
                """INSERT IGNORE INTO users
                   (id, email, name, username, provider, provider_uid, avatar, salt, password_hash, created_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    u["id"], u["email"].strip().lower(), (u.get("name") or "")[:120] or u["email"].split("@")[0],
                    u.get("username", "")[:80], u.get("provider", "email"), str(u.get("provider_uid", ""))[:64],
                    u.get("avatar", ""), u.get("salt", ""), u.get("password_hash", ""), created,
                ),
            )
        for token, s in (legacy.get("sessions") or {}).items():
            _run(
                cur,
                """INSERT IGNORE INTO sessions (token, user_id, login_method, created_at)
                   SELECT %s, id, provider, %s FROM users WHERE id=%s""",
                (token[:64], datetime.fromtimestamp(int(s.get("created_at") or time.time())), s.get("user_id", "")),
            )
    os.replace(LEGACY_JSON_DB, LEGACY_JSON_DB.replace(".json", ".migrated.json"))
    return imported


def init_db() -> None:
    global _initialized
    _initialized = True  # set first: the statements below go through execute()
    try:
        _create_schema()
    except Exception:
        _initialized = False
        raise


def _create_schema() -> None:
    pg = is_postgres()
    if not pg:
        cfg = _config()
        server = _connect(with_db=False)
        try:
            with server.cursor() as cur:
                cur.execute(
                    f"CREATE DATABASE IF NOT EXISTS `{cfg['database']}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
        except pymysql.MySQLError:
            pass  # hosted databases often forbid CREATE DATABASE; the database already exists there
        finally:
            server.close()
    # Tables, indexes and data fixes: versioned migrations, each applied once (see backend/migrations.py).
    from backend import migrations
    migrations.migrate()
    if not pg:
        imported = _migrate_legacy_json()
        if imported:
            print(f"[Vasco] {imported} compte(s) importé(s) de users_db.json vers MySQL.")
