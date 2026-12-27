"""Replay P1-07 against a disposable database and the production Web build."""

import asyncio
import hashlib
import json
import os
import platform
import secrets
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import psycopg
import uvicorn
from psycopg import sql
from psycopg.conninfo import make_conninfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.extend([str(ROOT), str(HERE.parent / "P1-06")])

import cluster
from browser import verify_browser
from checks import after_setup, before_setup, verify_isolation, verify_recovery

from app.api import DIST, app
from app.storage import migrate


def sources():
    paths = [
        *ROOT.glob("app/**/*.py"),
        *ROOT.glob("db/**/*.sql"),
        *ROOT.glob("web/src/**/*"),
        *ROOT.glob("web/dist/**/*"),
        ROOT / "web/index.html",
        ROOT / "web/package-lock.json",
        ROOT / "uv.lock",
        *HERE.glob("*.py"),
        Path(cluster.__file__),
    ]
    return {
        p.relative_to(ROOT).as_posix(): hashlib.sha256(
            p.read_bytes().replace(b"\r\n", b"\n")
        ).hexdigest()
        for p in sorted(paths)
        if p.is_file()
    }


def upgrade(db, emit):
    # Apply the immutable P1-06 release alone. Break the subsequent DDL after
    # both tables exist and verify the original history is intact.
    with TemporaryDirectory() as temp:
        name = "0001_initial.sql"
        (Path(temp) / name).write_bytes((migrate.MIGRATIONS / name).read_bytes())
        with patch.object(migrate, "MIGRATIONS", Path(temp)):
            assert migrate.migrate(db) == [name]
    db.execute("""
        CREATE FUNCTION break_upgrade() RETURNS event_trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF to_regclass('public.login_session') IS NOT NULL THEN
                RAISE EXCEPTION 'simulated failure';
            END IF;
        END $$;
        CREATE EVENT TRIGGER break_upgrade ON ddl_command_end WHEN TAG IN ('CREATE TABLE')
        EXECUTE FUNCTION break_upgrade()
    """)
    try:
        migrate.migrate(db)
        raise AssertionError("migration did not fail")
    except psycopg.errors.RaiseException as exc:
        result = db.execute("""
            SELECT to_regclass('identity_membership'),to_regclass('local_account'),
                   to_regclass('login_session'),array_agg(version) FROM schema_migrations
        """).fetchone()
        assert result == (None, None, None, [1])
        emit("migration_rollback", sqlstate=exc.sqlstate, remaining=result)
    db.execute("DROP EVENT TRIGGER break_upgrade; DROP FUNCTION break_upgrade()")
    applied = migrate.migrate(db)
    assert applied == [p.name for p in sorted(migrate.MIGRATIONS.glob("*.sql"))[1:]]
    assert applied[0] == "0002_identity.sql" and migrate.migrate(db) == []
    emit(
        "migration_retry",
        applied=applied,
        rerun=[],
        history=db.execute(
            "SELECT version,filename,sha256 FROM schema_migrations ORDER BY 1"
        ).fetchall(),
    )


@contextmanager
def server(dsn, key):
    with (
        patch.dict(
            os.environ, DATABASE_URL=dsn, SETUP_KEY=key, ALLOW_KEYLESS_SETUP="0"
        ),
        socket.socket() as sock,
    ):
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        service = uvicorn.Server(
            uvicorn.Config(app, log_level="warning", access_log=False)
        )
        worker = threading.Thread(
            target=service.run, kwargs={"sockets": [sock]}, daemon=True
        )
        worker.start()
        try:
            deadline = time.monotonic() + 10
            while not service.started:
                assert worker.is_alive() and time.monotonic() < deadline
                time.sleep(0.02)
            yield url
        finally:
            service.should_exit = True
            worker.join(10)
            assert not worker.is_alive()


def verify(db, dsn, out, emit):
    key = secrets.token_urlsafe(32)
    password = secrets.token_urlsafe(32)
    db.execute(
        sql.SQL("CREATE ROLE aet_identity LOGIN PASSWORD {}").format(
            sql.Literal(password)
        )
    )
    grants = (ROOT / "db/identity_grants.sql").read_text(encoding="utf8")
    upgrade(db, emit)
    db.execute(grants)
    identity_dsn = make_conninfo(dsn, user="aet_identity", password=password)
    with psycopg.connect(identity_dsn, autocommit=True) as auth:
        role = auth.execute("""
            SELECT current_user,rolsuper,rolbypassrls,has_table_privilege('conversation','SELECT'),
                   has_table_privilege('membership','SELECT') FROM pg_roles WHERE rolname=current_user
        """).fetchone()
        assert role == ("aet_identity", False, False, False, False)
        emit("role", role=role)
    with (
        server(identity_dsn, key) as url,
        httpx.Client(
            base_url=url, trust_env=False, headers={"X-Requested-With": "aet-web"}
        ) as client,
    ):
        before_setup(db, client, key, emit)
        user = asyncio.run(verify_browser(url, db, key, out, emit))
        member = after_setup(db, client, user, key, emit)
        asyncio.run(verify_isolation(url, db, user, member, out, emit))

    db.execute("CREATE DATABASE recovery_test TEMPLATE template0")
    with psycopg.connect(
        make_conninfo(dsn, dbname="recovery_test"), autocommit=True
    ) as other:
        assert migrate.migrate(other) == [
            p.name for p in sorted(migrate.MIGRATIONS.glob("*.sql"))
        ]
        other.execute(grants)
        with server(make_conninfo(identity_dsn, dbname="recovery_test"), "") as url:
            asyncio.run(verify_recovery(url, other, out, emit))


def main():
    assert __debug__ and (DIST / "index.html").is_file(), (
        "Run npm --prefix web run build first"
    )
    out = HERE / ".runtime"
    out.mkdir(exist_ok=True)
    files = sources()
    with (out / "evidence.jsonl").open("w", encoding="utf8", newline="\n") as log:

        def emit(case, **fields):
            row = dict(case=case, utc=datetime.now(UTC).isoformat(), **fields)
            print(
                json.dumps(row, ensure_ascii=False, default=str), file=log, flush=True
            )
            print(case, fields if case.endswith("summary") else "", flush=True)

        with cluster.cluster() as dsn, psycopg.connect(dsn, autocommit=True) as db:
            emit(
                "environment",
                host=platform.platform(),
                python=platform.python_version(),
                cores=os.cpu_count(),
                postgres=cluster.PG,
                psycopg=psycopg.__version__,
                uvicorn=uvicorn.__version__,
                db=db.execute("""SELECT version(), current_setting('transaction_isolation'),
                     current_setting('fsync'),current_setting('synchronous_commit')""").fetchone(),
                head=subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                ).strip(),
                sources_lf=files,
                command="uv run --frozen python tests/P1-07/run.py",
                external_business_requests=0,
                baseline="无基线",
            )
            verify(db, dsn, out, emit)
        assert sources() == files
        emit("PASS", shutdown=True)


if __name__ == "__main__":
    main()
