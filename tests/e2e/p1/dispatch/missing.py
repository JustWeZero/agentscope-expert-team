"""A published expert cannot execute when its deployment route is missing."""

import json
import os
import secrets
import socket
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
from probe import (
    API,
    BODY,
    LIVE,
    ROOT,
    check,
    credentials,
    emit,
    environment,
    lab,
    record,
)
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

from app.catalog.presets import publish
from app.models.broker import Broker, Connection
from app.models.gateway import Gateway
from app.runner import run_once
from app.runner.pool import Pool
from app.storage import Scope


@contextmanager
def slot(dsn, image):
    key = secrets.token_urlsafe(32)
    with subprocess.Popen(
        [sys.executable, "-I", "-u", str(ROOT / "tests/P1-10/service.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={"SystemRoot": os.environ["SystemRoot"]},
    ) as service:
        print(
            json.dumps([dsn, secrets.token_urlsafe(32), key, 25, 120]),
            file=service.stdin,
            flush=True,
        )
        pid, port = json.loads(service.stdout.readline())
        try:
            with Pool(
                f"http://127.0.0.1:{port}",
                key,
                pool=uuid4(),
                slot=uuid4(),
                context="desktop-linux",
                arch="amd64",
                image=image,
            ) as pool:
                record("pool", scheduler=pid, worker=pool.proc.pid, image=image)
                yield pool
        finally:
            service.communicate("\n", timeout=15)
            assert service.returncode == 0


def publish_local(db, port):
    scope = Scope(1, 1, 1, 1)
    route = Connection(
        scope,
        uuid4(),
        "local-vllm",
        "missing",
        "live",
        f"http://127.0.0.1:{port}/v1/chat/completions",
        uuid4(),
    )
    broker = Broker(
        "live", [(route, SecretStr(secrets.token_urlsafe(32)))], local_vllm_port=port
    )
    return publish(db, scope, broker, route, context_limit=2048)


def run(image):
    assert __debug__
    record(
        "source",
        commit=subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
    )
    with (
        patch.dict(os.environ, TASK_ADMISSION_OPEN="1"),
        environment() as (url, db, key),
        lab.client(url) as client,
        socket.socket() as reserved,
    ):
        check(
            client.post("auth/setup", json=credentials("owner") | {"setup_key": key}),
            201,
        )
        reserved.bind(("127.0.0.1", 0))
        admin = make_conninfo(**db.info.get_parameters(), password=db.info.password)
        scheduler = LIVE["scheduler_role"](
            db, admin, os.environ["TASK_DATABASE_URL"], emit
        )
        role = lab.role(db, admin, "aet_runner", "runner_grants.sql")
        for grants in ("model", "checkpoint"):
            db.execute((ROOT / f"db/{grants}_grants.sql").read_text("utf8"))
        db.execute("""
            INSERT INTO queue_policy(org_id,workspace_id,enabled,queue_limit,run_limit,isolation)
            VALUES (1,1,true,8,1,'sandbox')
        """)
        expert = publish_local(db, reserved.getsockname()[1])
        api = API(client)
        with (
            psycopg.connect(role, autocommit=True) as runner,
            slot(scheduler, image) as pool,
        ):
            (listed,) = api.call("read", "conversations")["experts"]
            assert (listed["resource_id"], listed["version"]) == (
                str(expert.resource_id),
                expert.version,
            )
            body = dict(
                BODY, resource_id=listed["resource_id"], version=listed["version"]
            )
            receipt = api.call("missing", "tasks", body, "missing")
            outcome = run_once(pool, runner, Gateway(Broker("live", [])), None)
            assert outcome and outcome["outcome"] == "model_unavailable", outcome
            snapshot = api.call("read", "tasks/" + receipt["root_id"])
            assert snapshot["state"] == "failed" and not snapshot["answer"]
            assert snapshot["blocked"]["code"] == "model_unavailable"
            assert api.call("replay", "tasks", body, "missing") == receipt
            assert (
                db.execute("""SELECT (SELECT count(*) FROM model_call),
                (SELECT count(*) FROM event WHERE kind='task.done'),
                (SELECT count(*) FROM expert_output WHERE body IS NOT NULL)""").fetchone()
                == (0, 0, 0)
            )
            record(
                "missing",
                task=outcome["task"],
                state=snapshot["state"],
                blocked=snapshot["blocked"]["code"],
                model_calls=0,
                answers=0,
                completed=0,
            )
    record("PASS", shutdown=True)


if __name__ == "__main__":
    path = (
        Path(sys.argv[1])
        if len(sys.argv) > 1
        else ROOT / "deploy/runner/offline/runner-amd64.id"
    )
    run(path.read_text().strip())
