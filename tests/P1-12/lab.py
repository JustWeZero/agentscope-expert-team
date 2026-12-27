"""Fresh loopback services, randomly named by this run. No application configuration."""

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT), *(str(HERE.parent / f"P1-{i:02}") for i in (3, 5, 1))]

from cluster import FS, PG, client, db, docker, ready

from app.scheduler import queue
from app.storage import migrate

FS_ID = "sha256:4e6d414b92e62aa96a4a1b7bbe7e2f147f661ea23ffc11b3faef7e2c69a97b2e"


def rustfs_image():
    descriptor = (
        "sha256:d56a18b722567850f35bb11f9767d145809e5a98548d4fd3b20fd77318db8774"
    )
    for name in (FS, FS_ID, "aet-p112-69bd3c4d:isolated"):
        result = subprocess.run(
            [
                "docker",
                "image",
                "inspect",
                name,
                "--format",
                "{{.Id}} {{.Architecture}}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            digest, arch = result.stdout.strip().split()
            if digest not in (FS.split("@")[-1], descriptor, FS_ID) or arch != "amd64":
                raise ValueError("unexpected RustFS config or architecture")
            emit(
                "rustfs",
                requested=FS,
                image=name,
                config=FS_ID,
                actual=digest,
                arch=arch,
            )
            return digest
    raise RuntimeError("preload the fixed amd64 RustFS image")


def emit(case, **results):
    print(
        json.dumps(
            dict(case=case, utc=datetime.now(UTC).isoformat(), **results),
            default=str,
            ensure_ascii=False,
        ),
        flush=True,
    )


def scheduler(role="aet_scheduler"):
    return psycopg.connect(
        host="127.0.0.1",
        port=os.environ["TEST_PG"],
        user=role,
        password=os.environ["TEST_P112_" + role],
        dbname="postgres",
        autocommit=True,
    )


@contextmanager
def cluster(storage=True):
    name = "p112-" + uuid4().hex[:12]
    os.environ["TEST_P112_BUCKET"] = name
    ids = []
    volumes = []

    def start(image, port, *names):
        flags = []
        for key in names:
            os.environ[key] = secrets.token_hex(18)
            flags.extend(("-e", key))
        cid = docker(
            "run",
            "-d",
            "--name",
            f"{name}-{port}",
            "--label",
            f"aet.p112={name}",
            "-p",
            f"127.0.0.1::{port}",
            *flags,
            image,
        )
        ids.append(cid)
        volumes.extend(
            v["Name"]
            for v in json.loads(docker("inspect", "--format", "{{json .Mounts}}", cid))
            if v["Type"] == "volume"
        )
        return docker("port", cid, str(port)).split(":")[-1]

    try:
        os.environ["TEST_PG"] = start(PG, 5432, "POSTGRES_PASSWORD")
        if not storage:
            ready(db).close()
            emit(
                "resources",
                name=name,
                ids=ids,
                volumes=volumes,
                pg=os.environ["TEST_PG"],
            )
            yield ids
            return
        os.environ["TEST_URL"] = "http://127.0.0.1:" + start(
            rustfs_image(), 9000, "RUSTFS_ACCESS_KEY", "RUSTFS_SECRET_KEY"
        )
        ready(db).close()
        s = client()
        ready(s.list_buckets)
        s.create_bucket(Bucket=name)
        emit(
            "resources",
            name=name,
            ids=ids,
            volumes=volumes,
            pg=os.environ["TEST_PG"],
            rustfs=os.environ["TEST_URL"],
        )
        yield ids
    finally:
        if ids:
            docker("rm", "-fv", *ids)
        left = docker("ps", "-aq", "--filter", f"label=aet.p112={name}")
        remaining = set(volumes).intersection(docker("volume", "ls", "-q").splitlines())
        emit("cleanup", name=name, containers=left, volumes=sorted(remaining))
        assert not left and not remaining


def install(control):
    original = migrate.MIGRATIONS
    with tempfile.TemporaryDirectory() as tmp:
        try:
            migrate.MIGRATIONS = Path(tmp)
            for file in sorted(original.glob("*.sql"))[:5]:
                shutil.copyfile(file, Path(tmp) / file.name)
            assert len(migrate.migrate(control)) == 5
        finally:
            migrate.MIGRATIONS = original
    control.execute("""CREATE FUNCTION abort_publication() RETURNS event_trigger LANGUAGE plpgsql AS $$
         BEGIN IF to_regclass('public.checkpoint_upload') IS NOT NULL THEN RAISE EXCEPTION 'abort'; END IF; END $$;
         CREATE EVENT TRIGGER interrupt ON ddl_command_end WHEN TAG IN ('ALTER TABLE') EXECUTE FUNCTION abort_publication()""")
    try:
        migrate.migrate(control)
        raise AssertionError("uninterrupted DDL")
    except psycopg.errors.RaiseException as error:
        before = control.execute("""SELECT max(version),to_regclass('public.checkpoint_upload'),
             strpos(pg_get_indexdef('public.lease_events'::regclass),'step.completed') FROM schema_migrations""").fetchone()
        assert before == (5, None, 0)
        emit("upgrade_rollback", state=before, sqlstate=error.sqlstate)
    control.execute("DROP EVENT TRIGGER interrupt; DROP FUNCTION abort_publication()")
    applied = migrate.migrate(control)
    assert "0006_checkpoints.sql" in applied and migrate.migrate(control) == []
    for role in ("aet_scheduler", "aet_acceptor", "aet_verifier"):
        os.environ["TEST_P112_" + role] = secrets.token_hex(24)
        control.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(os.environ["TEST_P112_" + role])
            )
        )
    for file in (
        "scheduler_grants.sql",
        "checkpoint_grants.sql",
        "operation_grants.sql",
    ):
        control.execute((ROOT / "db" / file).read_text("utf8"))
    control.execute("""
        INSERT INTO organization DEFAULT VALUES;
        INSERT INTO principal(org_id,is_owner) VALUES (1,true),(1,false);
        INSERT INTO workspace(org_id,kind) VALUES (1,'public');
        INSERT INTO membership(org_id,workspace_id,principal_id) VALUES (1,1,1),(1,1,2);
        INSERT INTO queue_policy VALUES(1,1,true,100,100,'sandbox');
        INSERT INTO resource(scope_id,kind,name) VALUES(1,'agent','same'),(2,'agent','same'),(1,'connection','original');
        INSERT INTO resource_version SELECT scope_id,resource_id,1,sha256('v1'),gen_random_uuid(),NULL FROM resource;
    """)
    emit(
        "migrated",
        files=applied,
        postgres=control.execute(
            "SELECT version(),current_setting('fsync'),current_setting('synchronous_commit')"
        ).fetchone(),
    )


def dispatch(control, task, scope, attempt):
    control.execute(
        """WITH emitted AS (
        INSERT INTO event(scope_id,task_id,attempt_no,kind) VALUES(%s,%s,%s,'task.submitted')
        RETURNING scope_id,task_id,attempt_no,event_id)
        INSERT INTO outbox SELECT scope_id,task_id,attempt_no,'dispatch','v1:1:0',event_id FROM emitted""",
        (scope, task, attempt),
    )


def claim(control, task, seconds=180):
    holder = control.execute("""INSERT INTO executor(holder,token_hash,v,capability,isolation,expires_at,pool_id,slot_id)
        VALUES (gen_random_uuid(),sha256(uuid_send(gen_random_uuid())),1,'direct','sandbox',clock_timestamp()+interval '10 minutes',gen_random_uuid(),gen_random_uuid())
        RETURNING holder""").fetchone()[0]
    with scheduler() as conn:
        offer = queue.scan(conn, holder)
        assert offer and int(offer.message.task_id) == task, (task, offer)
        ticket = queue.claim(conn, holder, offer, timedelta(seconds=seconds))
        assert ticket and queue.apply(conn, holder, ticket, "start")
        return ticket


def task_ticket(control, scope=1, seconds=180):
    with control.transaction():
        conv = control.execute(
            "INSERT INTO conversation(scope_id) VALUES(%s) RETURNING conversation_id",
            (scope,),
        ).fetchone()[0]
        root = control.execute(
            "INSERT INTO root_task(scope_id,conversation_id) VALUES(%s,%s) RETURNING root_id",
            (scope, conv),
        ).fetchone()[0]
        control.execute(
            "INSERT INTO revision VALUES(%s,%s,1,%s,'test')",
            (scope, root, sha256(b"test").digest()),
        )
        task = control.execute(
            """INSERT INTO task(scope_id,root_id,revision_no,resource_id,version)
            VALUES(%s,%s,1,%s,1) RETURNING task_id""",
            (scope, root, scope),
        ).fetchone()[0]
        control.execute(
            "INSERT INTO attempt(scope_id,task_id,attempt_no) VALUES(%s,%s,1)",
            (scope, task),
        )
        dispatch(control, task, scope, 1)
    return claim(control, task, seconds)
