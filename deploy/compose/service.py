"""Production process entry points. Only init can connect as the migration owner."""

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from threading import Event
from time import monotonic
from uuid import UUID

import psycopg
from psycopg import sql

env = os.environ


def secret(name):
    return Path("/run/secrets", name).read_text().strip()


def dsn(name):
    role = "aet" if name == "postgres" else "aet_" + name
    return f"postgresql://{role}:{secret(name)}@postgres/aet?connect_timeout=4"


def configure():
    from app.models.network import targets

    pool = UUID(env["AET_POOL"])
    if (
        env["AET_ARCH"] not in ("amd64", "arm64")
        or env["AET_TRACE"] not in ("0", "1")
        or env["TASK_ADMISSION_OPEN"] not in ("0", "1")
        or not 1 <= int(env["AET_SLOW_MS"]) <= 3_600_000
    ):
        raise ValueError("invalid deployment settings")
    for target in targets().values():
        if target.id in ("deepseek", "local-vllm") or target.ca_file not in (
            None,
            "/run/secrets/ca.pem",
        ):
            raise ValueError("internal HTTPS targets only")
        target.tls()
    return pool


def storage():
    from app.conversations.files import store

    env.update(
        AET_FILES_ENDPOINT="http://rustfs:9000",
        AET_FILES_BUCKET="aet",
        AET_FILES_ACCESS_KEY=secret("access_key"),
        AET_FILES_SECRET_KEY=secret("secret_key"),
    )
    return store()


def initialize(pool):
    from app.storage.migrate import migrate

    objects = storage()
    if not any(
        bucket["Name"] == objects.bucket
        for bucket in objects.client.list_buckets()["Buckets"]
    ):
        objects.client.create_bucket(Bucket=objects.bucket)
    objects.client.head_bucket(Bucket=objects.bucket)
    with psycopg.connect(dsn("postgres"), autocommit=True) as db:
        applied = migrate(db)
        with db.transaction():
            for name in (
                "identity",
                "tasks",
                "scheduler",
                "runner",
                "jobs",
                "monitor",
                "verifier",
                "acceptor",
            ):
                role = "aet_" + name
                if not db.execute(
                    "SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)
                ).fetchone():
                    options = (
                        sql.SQL("NOLOGIN")
                        if name in ("verifier", "acceptor")
                        else sql.SQL("LOGIN PASSWORD {}").format(
                            sql.Literal(secret(name))
                        )
                    )
                    db.execute(
                        sql.SQL("CREATE ROLE {} {}").format(
                            sql.Identifier(role), options
                        )
                    )
            for script in sorted(Path("db").glob("*_grants.sql")):
                db.execute(script.read_text())
            db.execute(Path(__file__).with_suffix(".sql").read_text())
            db.execute(
                sql.SQL("""
                CREATE OR REPLACE TRIGGER sandbox_queue AFTER INSERT ON workspace
                FOR EACH ROW EXECUTE FUNCTION initialize_sandbox_queue({})
                """).format(sql.Literal(str(pool)))
            )
            db.execute(
                """
                INSERT INTO queue_policy(org_id,workspace_id,enabled,queue_limit,run_limit,isolation,pool_id)
                SELECT org_id,workspace_id,true,100,4,'sandbox',%s FROM workspace
                ON CONFLICT DO NOTHING""",
                (pool,),
            )
    print(json.dumps({"migrations": len(applied), "storage": "ready"}))


def worker_check():
    with psycopg.connect(dsn("runner")) as db:
        row = db.execute(
            """
            SELECT 1 FROM executor WHERE pool_id=%s AND slot_id=%s AND holder=%s
              AND expires_at>clock_timestamp() AND agent_ready AND isolation='sandbox' AND v=1
            """,
            (env["AET_POOL"], env["AET_SLOT"], Path("/tmp/holder").read_text()),
        ).fetchone()
        if not row:
            raise RuntimeError("not registered")


def work(pool):
    from app.models.broker import Broker
    from app.models.gateway import Gateway
    from app.runner import run_once
    from app.runner.pool import Pool
    from app.sandbox.runtime import Runtime

    slot, arch = UUID(env["AET_SLOT"]), env["AET_ARCH"]
    image = subprocess.check_output(
        [
            "docker",
            "image",
            "inspect",
            "--platform",
            "linux/" + arch,
            env["AET_RUNNER"],
            "--format",
            "{{.Descriptor.digest}}",
        ],
        text=True,
        stderr=subprocess.DEVNULL,
    ).strip()
    runtime = Runtime(pool, slot, context="default", arch=arch, agent_image=image)
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    objects = storage()
    objects.client.head_bucket(Bucket=objects.bucket)
    runtime.reap()
    gateway = Gateway(Broker("live", []))
    with (
        psycopg.connect(dsn("runner"), autocommit=True) as db,
        Pool(
            "http://scheduler:8001",
            secret("sandbox_key"),
            pool=pool,
            slot=slot,
            context="default",
            arch=arch,
            image=image,
        ) as driver,
    ):
        Path("/tmp/holder").write_text(str(driver.holder))
        collect_at = 0
        while not stop.is_set():
            objects.client.head_bucket(Bucket=objects.bucket)
            result = run_once(driver, db, gateway, objects)
            if result:
                print(json.dumps({"pool": str(pool), **result}))
            elif monotonic() >= collect_at:
                objects.sweep(db, scan_bucket=False)
                runtime.reap()
                collect_at = monotonic() + 10
            else:
                stop.wait(0.25)


def main(action):
    if action == "worker-check":
        return worker_check()
    pool = configure()
    if action == "init":
        return initialize(pool)
    env["AET_MASTER_KEY"] = secret("master_key")
    if action == "worker":
        return work(pool)
    import uvicorn

    if action == "scheduler":
        env.update(
            SCHEDULER_DATABASE_URL=dsn("scheduler"),
            JOB_DATABASE_URL=dsn("jobs"),
            WORKER_KEY=secret("worker_key"),
            SANDBOX_KEY=secret("sandbox_key"),
        )
        uvicorn.run(
            "app.scheduler:factory",
            factory=True,
            host="0.0.0.0",
            port=8001,
            access_log=False,
            proxy_headers=False,
        )
    elif action == "api":
        storage()
        env.update(
            AET_DEPLOYMENT="compose",
            DATABASE_URL=dsn("identity"),
            TASK_DATABASE_URL=dsn("tasks"),
            MONITOR_DATABASE_URL=dsn("monitor"),
            SETUP_KEY=secret("setup_key"),
            AET_JOB_CALLBACKS=secret("callbacks"),
        )
        uvicorn.run(
            "app.api:app",
            host="0.0.0.0",
            port=8000,
            access_log=False,
            proxy_headers=True,
            forwarded_allow_ips="*",
        )
    else:
        raise ValueError("invalid service")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as exc:  # noqa: BLE001 - never expose credentials in process diagnostics
        print(
            json.dumps(
                {
                    "service": sys.argv[1],
                    "error": type(exc).__name__,
                    "sqlstate": getattr(exc, "sqlstate", None),
                }
            ),
            file=sys.stderr,
        )
        sys.exit(1)
