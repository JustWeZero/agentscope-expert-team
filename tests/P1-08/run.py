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
from checks import verify

from app import identity
from app.api import app
from app.storage import migrate


def sources():
    paths = [
        *ROOT.glob("app/**/*.py"),
        *ROOT.glob("db/**/*.sql"),
        *ROOT.glob("contracts/tasks/*.py"),
        ROOT / "contracts/tasks/examples.json",
        ROOT / "docs/design/api.md",
        ROOT / "uv.lock",
        *HERE.glob("*.py"),
        Path(cluster.__file__),
    ]
    return {
        p.relative_to(ROOT).as_posix(): hashlib.sha256(
            p.read_bytes().replace(b"\r\n", b"\n")
        ).hexdigest()
        for p in sorted(paths)
    }


def upgrade(db, emit):
    with TemporaryDirectory() as folder:
        for name in ["0001_initial.sql", "0002_identity.sql"]:
            (Path(folder) / name).write_bytes((migrate.MIGRATIONS / name).read_bytes())
        with patch.object(migrate, "MIGRATIONS", Path(folder)):
            assert len(migrate.migrate(db)) == 2
    db.execute("""
        CREATE FUNCTION interrupt() RETURNS event_trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'abort upgrade'; END $$;
        CREATE EVENT TRIGGER interrupt ON ddl_command_end WHEN TAG IN ('ALTER TABLE')
        EXECUTE FUNCTION interrupt()
    """)
    try:
        migrate.migrate(db)
        raise AssertionError("failed to interrupt migration")
    except psycopg.errors.RaiseException as exc:
        state = db.execute("""
            SELECT (SELECT array_agg(version ORDER BY version) FROM schema_migrations),
                   EXISTS (SELECT FROM information_schema.columns
                           WHERE table_name='revision' AND column_name='message')
        """).fetchone()
        assert state == ([1, 2], False)
        emit("migration_rollback", sqlstate=exc.sqlstate, history_and_message=state)
    db.execute("DROP EVENT TRIGGER interrupt; DROP FUNCTION interrupt()")
    assert migrate.migrate(db) == [
        "0003_revision_message.sql",
        "0004_dispatch.sql",
        "0005_sandbox.sql",
        "0006_checkpoints.sql",
        "0007_models.sql",
        "0008_expert.sql",
        "0009_turns.sql",
        "0010_conversations.sql",
        "0011_context.sql",
        "0012_reasoning.sql",
        "0013_requests.sql",
        "0014_tools.sql",
        "0015_tool_display.sql",
        "0016_registration.sql",
        "0017_recovery.sql",
        "0018_activity.sql",
        "0019_public_signup.sql",
    ]
    assert migrate.migrate(db) == []
    emit(
        "migration_retry",
        history=db.execute(
            "SELECT version,filename,sha256 FROM schema_migrations ORDER BY version"
        ).fetchall(),
        rerun=[],
    )


def role(db, dsn, name, grants, emit):
    password = secrets.token_hex(24)
    db.execute(
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(name), sql.Literal(password)
        )
    )
    db.execute((ROOT / "db" / grants).read_text(encoding="utf8"))
    url = make_conninfo(dsn, user=name, password=password)
    with psycopg.connect(url, autocommit=True) as client:
        row = client.execute("""
            SELECT current_user,rolsuper,rolbypassrls,
              has_table_privilege('login_session','SELECT'),
              has_table_privilege('task','SELECT'),has_table_privilege('resource_version','INSERT'),
              has_table_privilege('conversation','DELETE')
            FROM pg_roles WHERE rolname=current_user
        """).fetchone()
        assert row == (
            name,
            False,
            False,
            name == "aet_identity",
            name == "aet_tasks",
            False,
            False,
        )
        if name == "aet_tasks":
            assert client.execute("SELECT count(*) FROM membership").fetchone() == (0,)
        emit("role", user_super_bypass_sessions_tasks_publish_delete=row)
    return url


def seed(db, emit, *, owner_password=None):
    db.execute("""
        INSERT INTO organization DEFAULT VALUES;
        INSERT INTO principal(org_id,is_owner) VALUES (1,true),(1,false);
        INSERT INTO workspace(org_id,kind,personal_owner)
            VALUES (1,'public',NULL),(1,'personal',1),(1,'personal',2);
        INSERT INTO membership(org_id,workspace_id,principal_id)
            VALUES (1,1,1),(1,1,2),(1,2,1),(1,3,2);
        INSERT INTO resource(scope_id,kind,name)
            VALUES (1,'agent','preset'),(2,'agent','preset'),(1,'connection','not an agent');
        INSERT INTO resource_version
            SELECT scope_id,resource_id,1,sha256('preset v1'),
                   '00000000-0000-4000-8000-000000000001',NULL FROM resource;
        ALTER SEQUENCE event_event_id_seq RESTART WITH 9007199254740993
    """)
    accounts = {}
    for i, name in enumerate(("owner", "member"), 1):
        password = (
            owner_password
            if name == "owner" and owner_password
            else secrets.token_hex(20) + "A1"
        )
        salt = secrets.token_bytes(16)
        email = f"{name}@example.test"
        db.execute(
            "INSERT INTO local_account VALUES (1,%s,%s,%s,%s,1)",
            (i, email, salt, identity.derive(password, salt)),
        )
        accounts[name] = {"email": email, "password": password}
    emit(
        "seed",
        org=1,
        workspace=1,
        principals={"owner": 1, "member": 2},
        versions=db.execute(
            "SELECT scope_id,resource_id,kind,version,binding_ref FROM resource JOIN resource_version USING(scope_id,resource_id) ORDER BY resource_id"
        ).fetchall(),
    )
    return accounts


@contextmanager
def server(auth, tasks):
    timings = {}

    async def timed(scope, receive, send):
        if not scope.get("path", "").startswith("/api/"):
            return await app(scope, receive, send)
        start = time.perf_counter_ns()
        request_id, remaining = None, 0

        async def capture(message):
            nonlocal request_id, remaining
            if message["type"] == "http.response.start":
                headers = dict(message["headers"])
                request_id = headers[b"x-request-id"].decode()
                remaining = int(headers.get(b"content-length", 0))
            elif message["type"] == "http.response.body":
                remaining -= len(message.get("body", b""))
            if request_id and remaining == 0:
                timings[request_id] = (start, time.perf_counter_ns())
                request_id = None
            await send(message)

        await app(scope, receive, capture)

    with (
        patch.dict(
            os.environ,
            DATABASE_URL=auth,
            TASK_DATABASE_URL=tasks,
            TASK_ADMISSION_OPEN="1",
        ),
        socket.socket() as sock,
    ):
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/api/v1/"
        service = uvicorn.Server(
            uvicorn.Config(timed, log_level="warning", access_log=False)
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
            yield url, timings
        finally:
            service.should_exit = True
            worker.join(10)
            assert not worker.is_alive()


def main():
    assert __debug__
    out = HERE / ".runtime"
    out.mkdir(exist_ok=True)
    path = out / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f.jsonl")
    print(path, flush=True)
    files = sources()
    lock = threading.Lock()
    with path.open("x", encoding="utf8", newline="\n") as log:

        def emit(case, **fields):
            row = dict(case=case, utc=datetime.now(UTC).isoformat(), **fields)
            with lock:
                print(
                    json.dumps(row, ensure_ascii=False, default=str),
                    file=log,
                    flush=True,
                )
            if case != "http":
                print(case, fields if case == "summary" else "", flush=True)

        with cluster.cluster() as dsn, psycopg.connect(dsn, autocommit=True) as db:
            emit(
                "environment",
                host=platform.platform(),
                python=platform.python_version(),
                cores=os.cpu_count(),
                postgres=cluster.PG,
                psycopg=psycopg.__version__,
                httpx=httpx.__version__,
                uvicorn=uvicorn.__version__,
                db=db.execute("""SELECT version(),current_setting('transaction_isolation'),
                         current_setting('fsync'),current_setting('synchronous_commit')""").fetchone(),
                head=subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                ).strip(),
                sources_lf=files,
                command="uv run --frozen python tests/P1-08/run.py",
                baseline="无基线",
                external_business_requests=0,
            )
            upgrade(db, emit)
            accounts = seed(db, emit)
            db.execute("""
                INSERT INTO queue_policy
                SELECT org_id, workspace_id, true, 100, 1, 'probe' FROM workspace;
                INSERT INTO executor VALUES
                    (gen_random_uuid(), sha256('P1-08 fixture'), 1, 'direct', 'probe',
                     clock_timestamp() + interval '1 hour')
            """)
            auth = role(db, dsn, "aet_identity", "identity_grants.sql", emit)
            tasks = role(db, dsn, "aet_tasks", "task_grants.sql", emit)
            with server(auth, tasks) as (url, timings):
                verify(db, url, timings, accounts, emit)
                assert not timings
        assert sources() == files
        emit("PASS", shutdown=True)


if __name__ == "__main__":
    main()
