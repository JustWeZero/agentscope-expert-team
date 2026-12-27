"""Rerun the original P1-09 measurement alone in the checkout selected by cwd."""

import json
import platform
import runpy
import subprocess
import sys
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import psycopg

root = Path.cwd()
sys.path.insert(0, str(root / "tests/P1-09"))
run = SimpleNamespace(**runpy.run_path(str(root / "tests/P1-09/run.py")))
from scenarios import LEASE, measure


def emit(case, **values):
    print(
        json.dumps({"case": case, "utc": datetime.now(UTC), **values}, default=str),
        flush=True,
    )


def main():
    assert __debug__
    emit(
        "environment",
        head=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        host=platform.platform(),
        python=platform.python_version(),
        sources_lf=run.sources(),
    )
    fixture = run.fixture
    with run.isolated(True) as dsn, psycopg.connect(dsn, autocommit=True) as db:
        run.upgrade(db, emit)
        accounts = fixture.seed(db, emit)
        auth = fixture.role(db, dsn, "aet_identity", "identity_grants.sql", emit)
        tasks = fixture.role(db, dsn, "aet_tasks", "task_grants.sql", emit)
        service = run.scheduler_role(db, dsn, tasks, emit)
        with fixture.server(auth, tasks) as (base, timings), ExitStack() as stack:
            client = stack.enter_context(
                httpx.Client(
                    base_url=base,
                    headers={"X-Requested-With": "aet-web"},
                    trust_env=False,
                    timeout=12,
                )
            )
            owner = run.Client(client, "owner", timings, emit, {})
            assert (
                owner.call("login", "auth/login", accounts["owner"])["workspace_id"]
                == "1"
            )

            def submit(key):
                return owner.call(
                    "X10-09",
                    "tasks",
                    {
                        "command": "submit",
                        "resource_id": "1",
                        "version": 1,
                        "message": "P1-09 probe",
                    },
                    key,
                )

            with run.service(service, 15, LEASE, emit) as (url, key):
                run.protocol(
                    db,
                    owner,
                    {
                        "command": "submit",
                        "resource_id": "1",
                        "version": 1,
                        "message": "P1-09 probe",
                    },
                    url,
                    key,
                    emit,
                )
                with run.Actor(url, key) as a, run.Actor(url, key) as b:
                    measure(db, a, b, submit, emit)
            assert not timings
    emit("PASS", shutdown=True)


if __name__ == "__main__":
    main()
