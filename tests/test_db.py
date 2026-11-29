"""Database layer, on whichever engine the suite runs against (MySQL by default, PostgreSQL with
VASCO_TEST_DATABASE_URL): migrations, indexes, connection pool, housekeeping, backups."""
import os
import subprocess
import sys
import time
import urllib.parse
import uuid

import pytest

from backend import backup, db, maintenance, migrations
from tests.conftest import ROOT, needs_db

pytestmark = needs_db


def _uid():
    return "usr_" + uuid.uuid4().hex[:16]


def _make_user(email=None):
    uid = _uid()
    db.execute("INSERT INTO users (id, email, name, provider) VALUES (%s,%s,'Db Test','email')",
               (uid, email or f"{uid}@example.com"))
    return uid


# ----------------------------- Migrations -----------------------------
def test_migrations_are_recorded_and_idempotent():
    db.ensure_initialized()
    st = migrations.status()
    assert st["current"] == st["latest"] == migrations.MIGRATIONS[-1].version and not st["pending"]
    assert migrations.migrate() == []  # nothing left to apply
    versions = [m.version for m in migrations.MIGRATIONS]
    assert versions == sorted(versions) and len(set(versions)) == len(versions)


EXPECTED_INDEXES = {
    "sessions": {"idx_sessions_user", "idx_sessions_last_seen"},
    "oauth_states": {"idx_oauth_states_created"},
    "user_activity": {"idx_activity_user", "idx_activity_created"},
    "conversations": {"idx_conversations_updated"},
    "rate_limits": {"idx_rate_limits_expiry"},
    "agent_runs": {"idx_agent_runs_user", "idx_agent_runs_started", "idx_agent_runs_status"},
}


def test_expected_indexes_exist():
    if db.is_postgres():
        rows = db.query("SELECT tablename AS t, indexname AS i FROM pg_indexes WHERE schemaname = 'public'")
    else:
        rows = db.query("SELECT DISTINCT table_name AS t, index_name AS i FROM information_schema.statistics "
                        "WHERE table_schema = DATABASE()")
    found = {}
    for r in rows:
        found.setdefault(r["t"], set()).add(r["i"])
    for table, names in EXPECTED_INDEXES.items():
        assert names <= found.get(table, set()), (table, names - found.get(table, set()))


# ----------------------------- Pool -----------------------------
def test_pool_reuses_connections():
    db.query("SELECT 1 AS x")
    before = db.pool_stats()
    for _ in range(5):
        db.query("SELECT 1 AS x")
    after = db.pool_stats()
    assert after["reused"] - before["reused"] == 5 and after["opened"] == before["opened"]


def test_dead_pooled_connection_is_replaced_transparently():
    conn, created = db._checkout(fresh=True)
    conn.close()  # the server dropped it while it sat in the pool
    db._pool.put((conn, created, time.monotonic()))  # recently used: no ping before reuse
    retried = db.pool_stats()["retried"]
    assert db.query_one("SELECT 2 AS x")["x"] == 2
    assert db.pool_stats()["retried"] == retried + 1


def test_idle_connections_are_checked_before_reuse():
    conn, created = db._checkout(fresh=True)
    conn.close()
    db._pool.put((conn, created, time.monotonic() - db.IDLE_CHECK_S - 5))  # idle: pinged first
    dead = db.pool_stats()["dead"]
    assert db.query_one("SELECT 3 AS x")["x"] == 3
    assert db.pool_stats()["dead"] == dead + 1


# ----------------------------- Housekeeping -----------------------------
def test_maintenance_cleans_up():
    uid = _make_user()
    old_token, run_id = "old" + uuid.uuid4().hex, uuid.uuid4().hex[:16]
    db.execute("INSERT INTO sessions (token, user_id, last_seen_at) VALUES (%s,%s, NOW() - INTERVAL 90 DAY)",
               (old_token, uid))
    db.execute("INSERT INTO agent_runs (id, user_id, started_at) VALUES (%s,%s, NOW() - INTERVAL 3 HOUR)",
               (run_id, uid))
    db.execute("INSERT INTO oauth_states (state, payload, created_at) VALUES (%s,'{}', NOW() - INTERVAL 2 DAY)",
               ("st_old_" + uuid.uuid4().hex,))
    done = maintenance.run()
    assert done["sessions_expired"] >= 1 and done["runs_interrupted"] >= 1 and done["oauth_states"] >= 1
    assert not db.query_one("SELECT token FROM sessions WHERE token=%s", (old_token,))
    row = db.query_one("SELECT status, error_code FROM agent_runs WHERE id=%s", (run_id,))
    assert row["status"] == "error" and row["error_code"] == "interrupted"


def test_maintenance_runs_once_per_hour():
    db.execute("DELETE FROM rate_limits")
    assert maintenance.run_if_due() is True
    assert maintenance.run_if_due() is False


# ----------------------------- Backups -----------------------------
def _restore_env():
    """Environment pointing a subprocess at a second, empty database of the same engine."""
    env = dict(os.environ)
    if db.is_postgres():
        url = urllib.parse.urlparse(os.environ["DATABASE_URL"])
        with db.connection() as conn, conn.cursor() as cur:  # PostgreSQL has no CREATE DATABASE IF NOT EXISTS
            db._run(cur, "SELECT 1 AS present FROM pg_database WHERE datname = 'vasco_test_restore'")
            if not cur.fetchall():
                cur.execute("CREATE DATABASE vasco_test_restore")
        env["DATABASE_URL"] = url._replace(path="/vasco_test_restore").geturl()
    else:
        env["MYSQL_DATABASE"] = "vasco_test_restore"  # created by the app on first connection
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _cli(args, env):
    return subprocess.run([sys.executable, "-m", "backend.backup", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=180)


def test_backup_export_and_restore_roundtrip(tmp_path, monkeypatch):
    uid = _make_user()
    db.execute("INSERT INTO conversations (user_id, id, title, data, created_ms, updated_ms) "
               "VALUES (%s,'c1','Sauvegarde ✓ دارجة','[]',1,2)", (uid,))
    db.execute("INSERT INTO user_activity (user_id, kind, label) VALUES (%s,'login','test')", (uid,))
    from cryptography.fernet import Fernet
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", key)
    out = tmp_path / "vasco.vbak"
    counts = backup.export(str(out))
    assert counts["users"] >= 1 and counts["conversations"] >= 1
    assert not out.read_bytes().startswith(b"\x1f\x8b") and b"example.com" not in out.read_bytes()  # encrypted

    env = _restore_env()
    env["BACKUP_ENCRYPTION_KEY"] = key
    r = _cli(["restore", "--in", str(out), "--replace"], env)
    assert r.returncode == 0, r.stderr[-2000:]
    assert f"'users': {counts['users']}" in r.stdout and f"'conversations': {counts['conversations']}" in r.stdout

    # The restored copy exports the same rows (and the title survived the trip intact).
    out2 = tmp_path / "copy.jsonl.gz"
    r = _cli(["export", "--out", str(out2), "--plain"], env)
    assert r.returncode == 0, r.stderr[-2000:]
    assert f"'users': {counts['users']}" in r.stdout
    import gzip
    assert "Sauvegarde ✓ دارجة" in gzip.decompress(out2.read_bytes()).decode("utf-8")


def test_restore_refuses_a_wrong_key_or_a_non_empty_target(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", Fernet.generate_key().decode())
    out = tmp_path / "vasco.vbak"
    backup.export(str(out))
    env = _restore_env()
    env["BACKUP_ENCRYPTION_KEY"] = Fernet.generate_key().decode()  # another key
    r = _cli(["restore", "--in", str(out), "--replace"], env)
    assert r.returncode != 0 and "illisible" in (r.stdout + r.stderr)
    with pytest.raises(SystemExit):  # the test database has accounts: --replace is required
        backup.restore(str(out))
