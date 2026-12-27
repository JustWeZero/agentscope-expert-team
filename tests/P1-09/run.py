"""P1-09. Only fresh, isolated clusters supply database credentials."""

import argparse
import hashlib
import json
import os
import platform
import runpy
import secrets
import subprocess
import sys
import threading
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent / "P1-08"))

import run as fixture
from actors import Actor
from checks import Client
from gate import verify_gate
from scenarios import LEASE, health_loss, protocol, run_live

from app.storage import migrate

NATIVE = HERE.parent / "P1-04/cluster.py"


@contextmanager
def isolated(native):
    if native:
        start = runpy.run_path(str(NATIVE))["cluster"]
        with start() as settings:
            yield make_conninfo(**settings)
    else:
        with fixture.cluster.cluster() as dsn:
            yield dsn


def sources():
    files = [
        *ROOT.glob("app/**/*.py"),
        *ROOT.glob("db/**/*.sql"),
        *ROOT.glob("contracts/**/*.py"),
        *HERE.glob("*.py"),
        NATIVE,
        Path(fixture.__file__),
        Path(fixture.cluster.__file__),
        HERE.parent / "P1-08/checks.py",
        ROOT / "docs/design/executor.md",
        ROOT / "uv.lock",
    ]
    return {
        f.relative_to(ROOT).as_posix(): hashlib.sha256(
            f.read_text(encoding="utf8").encode()
        ).hexdigest()
        for f in sorted(files)
    }


def upgrade(db, emit):
    with TemporaryDirectory() as tmp:
        for path in sorted(migrate.MIGRATIONS.glob("*.sql"))[:3]:
            (Path(tmp) / path.name).write_bytes(path.read_bytes())
        with patch.object(migrate, "MIGRATIONS", Path(tmp)):
            assert len(migrate.migrate(db)) == 3
    db.execute("""
        CREATE FUNCTION abort_dispatch() RETURNS event_trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'abort'; END $$;
        CREATE EVENT TRIGGER abort_dispatch ON ddl_command_end WHEN TAG IN ('CREATE VIEW')
        EXECUTE FUNCTION abort_dispatch()
    """)
    try:
        migrate.migrate(db)
        raise AssertionError("dispatch migration did not rollback")
    except psycopg.errors.RaiseException as exc:
        state = db.execute("""SELECT array_agg(version ORDER BY version), to_regclass('executor'),
          to_regclass('queue_policy'),to_regprocedure('admission_status()'),
          EXISTS(SELECT FROM information_schema.columns WHERE table_name='event' AND column_name='lease_epoch')
          FROM schema_migrations""").fetchone()
        assert state == ([1, 2, 3], None, None, None, False)
        emit(
            "migration_rollback",
            sqlstate=exc.sqlstate,
            history_executor_policy_function_epoch=state,
        )
    db.execute("DROP EVENT TRIGGER abort_dispatch; DROP FUNCTION abort_dispatch()")
    applied = migrate.migrate(db)
    assert applied[0] == "0004_dispatch.sql" and migrate.migrate(db) == []
    emit(
        "migration",
        applied=applied,
        history=db.execute(
            "SELECT version,filename,sha256 FROM schema_migrations ORDER BY version"
        ).fetchall(),
        rerun=[],
    )
    for case, statement in [
        ("quota", "INSERT INTO queue_policy VALUES(1,1,true,0,1,'probe')"),
        ("foreign_space", "INSERT INTO queue_policy VALUES(1,999,true,1,1,'probe')"),
        (
            "worker_version",
            "INSERT INTO executor VALUES(gen_random_uuid(),sha256('a'),0,'direct','probe',now())",
        ),
    ]:
        try:
            db.execute(statement)
            raise AssertionError(case)
        except psycopg.IntegrityError as exc:
            assert exc.sqlstate == ("23503" if case == "foreign_space" else "23514")
            emit(
                "constraint",
                field=case,
                sqlstate=exc.sqlstate,
                name=exc.diag.constraint_name,
            )


def scheduler_role(db, dsn, tasks, emit):
    password = secrets.token_hex(24)
    db.execute(
        sql.SQL("CREATE ROLE aet_scheduler LOGIN PASSWORD {}").format(
            sql.Literal(password)
        )
    )
    db.execute((ROOT / "db/scheduler_grants.sql").read_text(encoding="utf8"))
    url = make_conninfo(dsn, user="aet_scheduler", password=password)
    for role, conn, checks in [
        (
            "aet_tasks",
            tasks,
            [
                "SELECT * FROM executor",
                "SELECT * FROM scheduler_candidates",
                "SELECT * FROM active_leases",
            ],
        ),
        (
            "aet_scheduler",
            url,
            [
                "SELECT message FROM revision",
                "SELECT * FROM login_session",
                "SELECT * FROM receipt",
                "UPDATE membership SET enabled=true",
                "UPDATE queue_policy SET enabled=true",
                "SELECT * FROM admission_status()",
            ],
        ),
    ]:
        with psycopg.connect(conn, autocommit=True) as client:
            assert client.execute(
                "SELECT NOT rolsuper AND NOT rolbypassrls FROM pg_roles WHERE rolname=current_user"
            ).fetchone() == (True,)
            assert client.execute("SELECT count(*) FROM membership").fetchone() == (0,)
            for query in checks:
                try:
                    client.execute(query)
                    raise AssertionError(query)
                except psycopg.errors.InsufficientPrivilege as exc:
                    emit(
                        "role_denied",
                        role=role,
                        query=query,
                        expected="42501",
                        actual=exc.sqlstate,
                    )
    return url


@contextmanager
def service(dsn, health, lease, emit):
    key = secrets.token_urlsafe(32)
    env = {"WORKER_KEY": key, "SCHEDULER_DATABASE_URL": dsn}
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]
    with subprocess.Popen(
        [sys.executable, "-I", "-u", str(HERE / "service.py"), str(health), str(lease)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=env,
        cwd=HERE,
    ) as proc:
        pid, port = map(int, proc.stdout.readline().split())
        emit("scheduler", pid=pid, health_s=health, lease_s=lease, port=port)
        try:
            yield f"http://127.0.0.1:{port}", key
        finally:
            proc.communicate("\n", timeout=12)
            assert proc.returncode == 0


def workflow(db, dsn, emit):
    upgrade(db, emit)
    accounts = fixture.seed(db, emit)
    auth = fixture.role(db, dsn, "aet_identity", "identity_grants.sql", emit)
    tasks = fixture.role(db, dsn, "aet_tasks", "task_grants.sql", emit)
    scheduler = scheduler_role(db, dsn, tasks, emit)
    with fixture.server(auth, tasks) as (base, timings), ExitStack() as stack:

        def user(role):
            client = stack.enter_context(
                httpx.Client(
                    base_url=base,
                    headers={"X-Requested-With": "aet-web"},
                    trust_env=False,
                    timeout=12,
                )
            )
            actor = Client(client, role, timings, emit, {})
            assert (
                actor.call("login", "auth/login", accounts[role])["workspace_id"] == "1"
            )
            return actor

        owner, member = user("owner"), user("member")
        body = {
            "command": "submit",
            "resource_id": "1",
            "version": 1,
            "message": "P1-09 probe",
        }

        def submit(key):
            return owner.call("X10-09", "tasks", body, key)

        with service(scheduler, 15, LEASE, emit) as (url, key):
            protocol(db, owner, body, url, key, emit)
            with Actor(url, key) as a, Actor(url, key) as b:
                assert a.pid != b.pid and a.holder != b.holder
                emit("workers", actors=[(x.pid, x.holder) for x in (a, b)])
                run_live(db, a, b, owner, member, body, submit, emit)
        with (
            service(scheduler, 2.5, 5, emit) as (url, key),
            Actor(url, key) as a,
            Actor(url, key) as b,
        ):
            emit("workers", actors=[(x.pid, x.holder) for x in (a, b)])
            health_loss(db, a, b, submit, emit)
        with (
            service(scheduler, 30, 20, emit) as (url, key),
            Actor(url, key) as a,
            Actor(url, key) as b,
        ):
            emit("workers", actors=[(x.pid, x.holder) for x in (a, b)])
            verify_gate(db, a, b, submit, emit)
        assert not timings
        assert db.execute("SELECT count(*) FROM operation").fetchone() == (0,)


def main():
    assert __debug__
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--native", action="store_true", help="Use the P1-04 Windows PostgreSQL package"
    )
    native = parser.parse_args().native
    out = HERE / ".runtime"
    out.mkdir(exist_ok=True)
    path = out / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f.jsonl")
    print(path, flush=True)
    files = sources()
    lock = threading.Lock()
    with path.open("x", encoding="utf8", newline="\n") as log:

        def emit(case, **fields):
            with lock:
                print(
                    json.dumps(
                        dict(case=case, utc=datetime.now(UTC).isoformat(), **fields),
                        ensure_ascii=False,
                        default=str,
                    ),
                    file=log,
                    flush=True,
                )
            if case not in ("http", "role_denied"):
                print(case, fields if case == "summary" else "", flush=True)

        with (
            isolated(native) as dsn,
            psycopg.connect(dsn, autocommit=True) as db,
        ):
            emit(
                "environment",
                host=platform.platform(),
                cores=os.cpu_count(),
                python=platform.python_version(),
                postgres="P1-04 Windows native" if native else fixture.cluster.PG,
                psycopg=psycopg.__version__,
                httpx=httpx.__version__,
                uvicorn=fixture.uvicorn.__version__,
                pid=os.getpid(),
                db=db.execute("""SELECT version(),current_setting('transaction_isolation'),
                    current_setting('fsync'),current_setting('synchronous_commit')""").fetchone(),
                head=subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                ).strip(),
                command="uv run --frozen python tests/P1-09/run.py"
                + (" --native" if native else ""),
                sources_lf=files,
                baseline="无基线",
                external_business_requests=0,
            )
            workflow(db, dsn, emit)
        assert sources() == files
        emit("PASS", shutdown=True)


if __name__ == "__main__":
    main()
