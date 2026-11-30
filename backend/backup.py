"""
Logical backups of the Vasco database, portable between MySQL and PostgreSQL.

    python -m backend.backup export --out vasco.vbak           # encrypted (needs BACKUP_ENCRYPTION_KEY)
    python -m backend.backup export --out vasco.jsonl.gz --plain   # unencrypted, for a local copy
    python -m backend.backup restore --in vasco.vbak [--replace]
    python -m backend.backup key                               # prints a new encryption key

The file holds one JSON line per row (gzip), plus a header with the schema version. Backups contain
password hashes, conversations and e-mail addresses: anything stored outside this machine must be
encrypted (Fernet: AES-128-CBC + HMAC-SHA256). Restoring needs the same key.

Export reads through a plain connection: it never runs migrations on the source database. Restore first
brings the target to the current schema, then loads the rows (users first, then the tables that refer to them).
"""
from __future__ import annotations

import argparse
import datetime as dt
import decimal
import gzip
import io
import json
import os
import sys
from typing import Any, Dict, Iterator, List

from backend import db

FORMAT = "vasco-backup"
# Order matters on restore: users first (the others reference them).
TABLES = ["users", "sessions", "user_profiles", "user_stats", "user_daily_usage", "user_activity",
          "conversations", "agent_runs", "videos"]
# Tables added by later migrations: a database from before them simply has nothing to export there.
OPTIONAL_TABLES = {"videos"}
# Not backed up: rate_limits and oauth_states (short-lived), error_events (monitoring),
# schema_migrations (rebuilt by restore). The video files themselves stay in the bucket.
BATCH = 500


def _fernet():
    from cryptography.fernet import Fernet
    key = os.getenv("BACKUP_ENCRYPTION_KEY", "").strip()
    if not key:
        raise SystemExit("BACKUP_ENCRYPTION_KEY manquante (python -m backend.backup key pour en créer une), "
                         "ou --plain pour une copie locale non chiffrée.")
    return Fernet(key.encode())


def _jsonable(value: Any) -> Any:
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat(sep=" ") if isinstance(value, dt.datetime) else value.isoformat()
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return value


def _rows(cur: Any, table: str) -> Iterator[Dict[str, Any]]:
    db._run(cur, f"SELECT * FROM {table}")
    while True:
        chunk = cur.fetchmany(BATCH)
        if not chunk:
            return
        for row in chunk:
            yield {k: _jsonable(v) for k, v in row.items()}


def export(out_path: str, encrypt: bool = True) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    raw = io.BytesIO()
    with gzip.GzipFile(fileobj=raw, mode="wb") as gz, db.connection() as conn, conn.cursor() as cur:
        try:
            db._run(cur, "SELECT MAX(version) AS v FROM schema_migrations")
            schema_version = int((cur.fetchall() or [{}])[0].get("v") or 0)
        except db.DRIVER_ERRORS:  # a database from before versioned migrations
            schema_version = 0
        header = {"format": FORMAT, "version": 1, "schema_version": schema_version, "tables": TABLES,
                  "source": "postgresql" if db.is_postgres() else "mysql",
                  "created_at": dt.datetime.now(dt.timezone.utc).isoformat()}
        gz.write((json.dumps(header) + "\n").encode())
        for table in TABLES:
            n = 0
            try:
                for row in _rows(cur, table):
                    gz.write((json.dumps({"t": table, "r": row}, ensure_ascii=False) + "\n").encode())
                    n += 1
            except db.DRIVER_ERRORS:
                if table not in OPTIONAL_TABLES:
                    raise
            counts[table] = n
    data = raw.getvalue()
    if encrypt:
        data = _fernet().encrypt(data)
    with open(out_path, "wb") as f:
        f.write(data)
    return counts


def _read(in_path: str) -> List[str]:
    with open(in_path, "rb") as f:
        data = f.read()
    if not data.startswith(b"\x1f\x8b"):  # not gzip: an encrypted backup
        from cryptography.fernet import InvalidToken
        try:
            data = _fernet().decrypt(data)
        except InvalidToken:
            raise SystemExit("Sauvegarde illisible : mauvaise BACKUP_ENCRYPTION_KEY ou fichier abîmé.")
    return gzip.decompress(data).decode("utf-8").splitlines()


def restore(in_path: str, replace: bool = False) -> Dict[str, int]:
    lines = _read(in_path)
    header = json.loads(lines[0])
    if header.get("format") != FORMAT:
        raise SystemExit("Ce fichier n'est pas une sauvegarde Vasco.")
    db.ensure_initialized()  # target at the current schema (runs the migrations)
    pg = db.is_postgres()
    by_table: Dict[str, List[Dict[str, Any]]] = {t: [] for t in TABLES}
    for line in lines[1:]:
        item = json.loads(line)
        if item["t"] in by_table:
            by_table[item["t"]].append(item["r"])
    counts: Dict[str, int] = {}
    with db.connection() as conn:
        ctx = conn.transaction() if pg else _mysql_transaction(conn)
        with ctx, conn.cursor() as cur:
            db._run(cur, "SELECT COUNT(*) AS n FROM users")
            if (cur.fetchall() or [{}])[0].get("n") and not replace:
                raise SystemExit("La base cible contient déjà des comptes : ajoutez --replace pour l'écraser.")
            if replace:
                for table in reversed(TABLES):
                    db._run(cur, f"DELETE FROM {table}")
            for table in TABLES:
                rows = by_table[table]
                counts[table] = len(rows)
                if not rows:
                    continue
                cols = list(rows[0].keys())
                sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})"
                values = [tuple(json.dumps(r.get(c)) if isinstance(r.get(c), (dict, list)) else r.get(c)
                                for c in cols) for r in rows]
                for i in range(0, len(values), BATCH):
                    cur.executemany(db._pg_sql(sql) if pg else sql, values[i:i + BATCH])
            if pg:  # explicit ids were inserted: move the sequence past them
                db._run(cur, "SELECT setval(pg_get_serial_sequence('user_activity', 'id'), "
                             "COALESCE((SELECT MAX(id) FROM user_activity), 1))")
    return counts


class _mysql_transaction:
    """All-or-nothing restore on MySQL (the connection is in autocommit mode otherwise)."""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        self.conn.begin()
        return self

    def __exit__(self, exc_type, exc, tb):
        (self.conn.rollback if exc_type else self.conn.commit)()
        return False


def main(argv: List[str]) -> None:
    ap = argparse.ArgumentParser(prog="python -m backend.backup")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("--out", required=True)
    e.add_argument("--plain", action="store_true", help="sans chiffrement (copie locale uniquement)")
    r = sub.add_parser("restore")
    r.add_argument("--in", dest="inp", required=True)
    r.add_argument("--replace", action="store_true", help="efface les données de la base cible d'abord")
    sub.add_parser("key")
    args = ap.parse_args(argv)
    if args.cmd == "key":
        from cryptography.fernet import Fernet
        print(Fernet.generate_key().decode())
        return
    print(db.describe())
    if args.cmd == "export":
        print("Exporté :", export(args.out, encrypt=not args.plain), "->", args.out)
    else:
        print("Restauré :", restore(args.inp, replace=args.replace))


if __name__ == "__main__":
    main(sys.argv[1:])
