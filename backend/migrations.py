"""
Versioned database migrations (MySQL and PostgreSQL).

Each migration runs once per database and is recorded in `schema_migrations`. The server applies pending
ones at startup, under a database lock so that several serverless instances starting together don't race.

    python -m backend.migrations status     # current / latest version, pending migrations
    python -m backend.migrations up         # apply pending migrations

Rules: never edit a migration that has been applied somewhere; add a new one. Write the MySQL dialect
(translated by db._pg_sql) or give `mysql=` / `pg=` variants, and use Index(...) for indexes (MySQL has no
CREATE INDEX IF NOT EXISTS).
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

from backend import db

LOCK_NAME = "vasco_schema_migrations"
PG_LOCK_ID = 727_183_401  # any constant shared by every instance


@dataclass
class Index:
    table: str
    name: str
    columns: Sequence[str]

    def apply(self, cur: Any, pg: bool) -> None:
        cols = ", ".join(self.columns)
        if pg:
            db._run(cur, f"CREATE INDEX IF NOT EXISTS {self.name} ON {self.table} ({cols})")
            return
        db._run(cur, "SELECT 1 AS present FROM information_schema.statistics "
                     "WHERE table_schema = DATABASE() AND table_name = %s AND index_name = %s", (self.table, self.name))
        if not cur.fetchall():
            db._run(cur, f"CREATE INDEX {self.name} ON {self.table} ({cols})")


@dataclass
class Migration:
    version: int
    name: str
    sql: List[str] = field(default_factory=list)       # both databases (MySQL dialect)
    mysql: List[str] = field(default_factory=list)     # MySQL only
    pg: List[str] = field(default_factory=list)        # PostgreSQL only
    indexes: List[Index] = field(default_factory=list)
    run: Optional[Callable[[Any, bool], None]] = None  # custom step: run(cursor, is_postgres)

    def apply(self, cur: Any, pg: bool) -> None:
        for stmt in self.sql + (self.pg if pg else self.mysql):
            db._run(cur, stmt)
        for index in self.indexes:
            index.apply(cur, pg)
        if self.run:
            self.run(cur, pg)


def _baseline(cur: Any, pg: bool) -> None:
    """The schema as it stood before versioned migrations (idempotent: CREATE ... IF NOT EXISTS)."""
    for stmt in db.PG_SCHEMA if pg else db.SCHEMA:
        cur.execute(stmt)


def _backfill_profiles(cur: Any, pg: bool) -> None:
    first_name = "SPLIT_PART(name, ' ', 1)" if pg else "SUBSTRING_INDEX(name, ' ', 1)"
    db._run(cur, f"""INSERT IGNORE INTO user_profiles (user_id, first_name, last_name)
                     SELECT id, {first_name}, TRIM(SUBSTRING(name, CHAR_LENGTH({first_name}) + 1)) FROM users""")
    db._run(cur, "INSERT IGNORE INTO user_stats (user_id) SELECT id FROM users")


MIGRATIONS: List[Migration] = [
    Migration(1, "baseline schema", run=_baseline),
    Migration(
        2, "indexes for expiry clean-ups",
        indexes=[
            Index("sessions", "idx_sessions_last_seen", ["last_seen_at"]),
            Index("oauth_states", "idx_oauth_states_created", ["created_at"]),
            Index("agent_runs", "idx_agent_runs_status", ["status", "started_at"]),
            Index("user_activity", "idx_activity_created", ["created_at"]),
        ],
    ),
    Migration(
        3, "one-time data fixes (were re-run at every cold start)",
        mysql=[
            "ALTER TABLE user_profiles ALTER cover_theme SET DEFAULT 'nebula'",
            "UPDATE users SET avatar=REPLACE(avatar, 'background=2563eb', 'background=7c3aed') "
            "WHERE avatar LIKE 'https://ui-avatars.com/%background=2563eb%'",
        ],
        run=_backfill_profiles,
    ),
    Migration(
        4, "videos saved to cloud storage",
        mysql=["""CREATE TABLE IF NOT EXISTS videos (
            id           VARCHAR(32)  NOT NULL PRIMARY KEY,
            user_id      VARCHAR(32)  NOT NULL,
            object_key   VARCHAR(255) NOT NULL,
            title        VARCHAR(200) NOT NULL DEFAULT '',
            aspect       VARCHAR(8)   NOT NULL DEFAULT '9:16',
            duration_s   INT          NOT NULL DEFAULT 0,
            size_bytes   BIGINT       NOT NULL DEFAULT 0,
            status       VARCHAR(16)  NOT NULL DEFAULT 'uploading',
            created_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT fk_videos_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"""],
        pg=["""CREATE TABLE IF NOT EXISTS videos (
            id           VARCHAR(32)  NOT NULL PRIMARY KEY,
            user_id      VARCHAR(32)  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            object_key   VARCHAR(255) NOT NULL,
            title        VARCHAR(200) NOT NULL DEFAULT '',
            aspect       VARCHAR(8)   NOT NULL DEFAULT '9:16',
            duration_s   INTEGER      NOT NULL DEFAULT 0,
            size_bytes   BIGINT       NOT NULL DEFAULT 0,
            status       VARCHAR(16)  NOT NULL DEFAULT 'uploading',
            created_at   TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""],
        indexes=[Index("videos", "idx_videos_user", ["user_id", "created_at"])],
    ),
    Migration(
        5, "error monitoring; query time limit through the PostgreSQL pooler",
        mysql=["""CREATE TABLE IF NOT EXISTS error_events (
            fingerprint      VARCHAR(40)  NOT NULL PRIMARY KEY,
            source           VARCHAR(10)  NOT NULL DEFAULT 'server',
            kind             VARCHAR(120) NOT NULL DEFAULT '',
            message          VARCHAR(500) NOT NULL DEFAULT '',
            location         VARCHAR(255) NOT NULL DEFAULT '',
            stack            TEXT         NULL,
            times_seen       INT          NOT NULL DEFAULT 1,
            first_seen       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_request_id  VARCHAR(64)  NOT NULL DEFAULT '',
            last_user_id     VARCHAR(32)  NOT NULL DEFAULT '',
            release_tag      VARCHAR(40)  NOT NULL DEFAULT '',
            resolved         TINYINT(1)   NOT NULL DEFAULT 0
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"""],
        pg=["""CREATE TABLE IF NOT EXISTS error_events (
            fingerprint      VARCHAR(40)  NOT NULL PRIMARY KEY,
            source           VARCHAR(10)  NOT NULL DEFAULT 'server',
            kind             VARCHAR(120) NOT NULL DEFAULT '',
            message          VARCHAR(500) NOT NULL DEFAULT '',
            location         VARCHAR(255) NOT NULL DEFAULT '',
            stack            TEXT         NULL,
            times_seen       INTEGER      NOT NULL DEFAULT 1,
            first_seen       TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen        TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_request_id  VARCHAR(64)  NOT NULL DEFAULT '',
            last_user_id     VARCHAR(32)  NOT NULL DEFAULT '',
            release_tag      VARCHAR(40)  NOT NULL DEFAULT '',
            resolved         SMALLINT     NOT NULL DEFAULT 0
        )""",
            # Behind a transaction-mode pooler (Neon "-pooler" URLs) a session can't SET statement_timeout,
            # so it becomes the default of the app's database role: no query can hold a request for minutes.
            # Skipped where the role may not change its own defaults.
            """DO $$ BEGIN
                EXECUTE format('ALTER ROLE %I SET statement_timeout = %L', current_user, '30s');
                EXECUTE format('ALTER ROLE %I SET idle_in_transaction_session_timeout = %L', current_user, '60s');
            EXCEPTION WHEN insufficient_privilege THEN NULL;
            END $$"""],
        indexes=[Index("error_events", "idx_error_events_seen", ["resolved", "last_seen"])],
    ),
]

_TABLE_SQL = """CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INT          NOT NULL PRIMARY KEY,
    name        VARCHAR(200) NOT NULL,
    applied_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
)"""


def _applied(cur: Any) -> Dict[int, str]:
    db._run(cur, _TABLE_SQL)
    db._run(cur, "SELECT version, name FROM schema_migrations")
    return {int(r["version"]): r["name"] for r in cur.fetchall()}


def _apply_pending(cur: Any, pg: bool) -> List[int]:
    done: List[int] = []
    applied = _applied(cur)  # read under the lock: another instance may just have migrated
    for m in sorted(MIGRATIONS, key=lambda m: m.version):
        if m.version in applied:
            continue
        m.apply(cur, pg)
        db._run(cur, "INSERT INTO schema_migrations (version, name) VALUES (%s, %s)", (m.version, m.name))
        done.append(m.version)
        print(f"[Vasco] Migration {m.version} appliquée : {m.name}")
    return done


def migrate() -> List[int]:
    """Applies pending migrations in order; returns the versions applied now."""
    pg = db.is_postgres()
    # Every serverless cold start comes through here: when the schema is already current, one cheap read
    # replaces the lock and the checks below (and instances starting together don't queue on the lock).
    try:
        if current_version() >= MIGRATIONS[-1].version:
            return []
    except db.DatabaseError:
        pass  # no schema_migrations table yet: the full path creates it
    with db.connection() as conn:
        if pg:
            # One transaction: PostgreSQL DDL is transactional (a failed migration leaves nothing behind), and a
            # transaction-scoped advisory lock also holds through a PgBouncer pooler (Neon "-pooler" URLs).
            with conn.transaction(), conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (PG_LOCK_ID,))
                return _apply_pending(cur, pg)
        # MySQL commits DDL implicitly: a named lock serialises instances instead.
        with conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s, 60) AS got", (LOCK_NAME,))
            if not (cur.fetchall() or [{}])[0].get("got"):
                raise db.DatabaseError("Migrations : verrou non obtenu (une autre instance migre encore ?).")
            try:
                return _apply_pending(cur, pg)
            finally:
                cur.execute("SELECT RELEASE_LOCK(%s)", (LOCK_NAME,))


def status() -> Dict[str, Any]:
    with db.connection() as conn, conn.cursor() as cur:
        applied = _applied(cur)
    latest = max(m.version for m in MIGRATIONS)
    return {
        "current": max(applied) if applied else 0,
        "latest": latest,
        "pending": [f"{m.version} {m.name}" for m in MIGRATIONS if m.version not in applied],
    }


def current_version() -> int:
    with db.connection() as conn, conn.cursor() as cur:
        db._run(cur, "SELECT MAX(version) AS v FROM schema_migrations")
        row = (cur.fetchall() or [{}])[0]
    return int(row.get("v") or 0)


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "status"
    print(db.describe())
    if command == "up":
        applied = migrate()
        print(f"Appliquées : {applied or 'aucune (à jour)'}")
    print(status())
