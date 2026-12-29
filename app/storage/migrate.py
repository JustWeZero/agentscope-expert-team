"""Apply the repository migrations to the database named by DATABASE_URL."""

import hashlib
import os
import re
import sys
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.pq import TransactionStatus
from psycopg.rows import tuple_row

MIGRATIONS = Path(__file__).resolve().parents[2] / "db" / "migrations"


class MigrationError(Exception):
    pass


def _backfill_event_cursors(cur: psycopg.Cursor, script: str) -> None:
    # 0013 left pre-ledger compression events without request IDs. PostgreSQL
    # rechecks NOT VALID constraints even on a cursor-only UPDATE. Fence writers
    # until 0025 has updated the old rows and restored the original check.
    cur.execute("LOCK TABLE public.event IN ACCESS EXCLUSIVE MODE")
    cur.execute("""
        SELECT pg_get_constraintdef(oid) FROM pg_constraint
        WHERE conrelid='public.event'::regclass AND conname='compression_request'
          AND NOT convalidated AND EXISTS (
            SELECT FROM public.event WHERE request_id IS NULL
            AND kind IN ('context.compacting','context.compacted')
          )
    """)
    original = cur.fetchone()
    if original:
        cur.execute("ALTER TABLE public.event DROP CONSTRAINT compression_request")
    cur.execute(script)
    if original:
        cur.execute(
            "ALTER TABLE public.event ADD CONSTRAINT compression_request " + original[0]
        )


def migrate(conn: psycopg.Connection) -> list[str]:
    """Apply pending files atomically and return their filenames in order."""
    if not conn.autocommit or conn.info.transaction_status != TransactionStatus.IDLE:
        raise MigrationError("Migration requires an idle autocommit connection.")
    files = sorted(MIGRATIONS.glob("*.sql"))
    if not files:
        raise MigrationError("No migration files found.")

    applied = []
    with conn.transaction(), conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        cur.execute("SET LOCAL search_path = public, pg_temp")
        cur.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('public.schema_migrations', 0))"
        )
        cur.execute("""
            CREATE TABLE IF NOT EXISTS public.schema_migrations (
                version integer PRIMARY KEY,
                filename text NOT NULL UNIQUE,
                sha256 text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT clock_timestamp()
            )
        """)
        cur.execute("""
            SELECT version, filename, sha256 FROM public.schema_migrations ORDER BY version
        """)
        history = cur.fetchall()
        if len(history) > len(files):
            raise MigrationError(
                "Database contains migrations missing from this release."
            )
        for version, path in enumerate(files, 1):
            if not re.fullmatch(rf"{version:04d}_[a-z][a-z0-9_]*\.sql", path.name):
                raise MigrationError(
                    f"Invalid migration sequence at version {version}."
                )
            script = path.read_text(encoding="utf-8")
            record = (
                version,
                path.name,
                hashlib.sha256(script.encode("utf-8")).hexdigest(),
            )
            if version <= len(history):
                if history[version - 1] != record:
                    raise MigrationError(
                        f"Migration history mismatch at version {version}."
                    )
                continue
            if path.name == "0025_recovery.sql":
                _backfill_event_cursors(cur, script)
            else:
                cur.execute(script)
            cur.execute(
                "INSERT INTO public.schema_migrations (version, filename, sha256) "
                "VALUES (%s, %s, %s)",
                record,
            )
            applied.append(path.name)
    return applied


def main() -> int:
    try:
        dsn = os.environ.get("DATABASE_URL", "").strip()
        params = conninfo_to_dict(dsn)
        if not params.get("host") or not params.get("dbname"):
            raise MigrationError("DATABASE_URL must specify a host and database name.")
        with psycopg.connect(dsn, autocommit=True) as conn:
            applied = migrate(conn)
    except MigrationError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (psycopg.Error, OSError, ValueError) as exc:
        code = exc.sqlstate if isinstance(exc, psycopg.Error) else None
        reason = f"SQLSTATE {code}" if code else type(exc).__name__
        print(f"Database migration failed ({reason}).", file=sys.stderr)
        return 1
    print("Applied " + ", ".join(applied) if applied else "Database is up to date.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
