"""Park a real ask_user step for 24 wall-clock hours without keeping services alive."""

import argparse
import base64
import json
import os
import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
from budget import asks, freeze, reply_to, sandbox_run
from controls import BASE, ROOT, SCOPE, expect, key, snapshot, submit
from lifecycle import API, DB, Handler, emit, formal_space, respond
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

from app.catalog.presets import publish
from app.checkpoints import Store
from app.models.broker import Broker, Connection
from app.models.gateway import Gateway
from app.storage.migrate import migrate

ARCHIVES = ROOT / ".runtime" / "P3-04"


def _sandbox_image():
    return os.environ["AET_TEST_RUNNER_IMAGE"]


def _dump_database(cid, path):
    with path.open("xb") as dump:
        subprocess.run(
            [
                "docker",
                "exec",
                cid,
                "pg_dump",
                "-U",
                "postgres",
                "--format=custom",
                "--no-owner",
                "--no-acl",
                "postgres",
            ],
            stdout=dump,
            check=True,
            timeout=60,
        )


def _objects(store):
    entries = {}
    for page in store.client.get_paginator("list_objects_v2").paginate(
        Bucket=store.bucket
    ):
        for item in page.get("Contents", []):
            name = item["Key"]
            payload = store.client.get_object(Bucket=store.bucket, Key=name)[
                "Body"
            ].read()
            entries[name] = base64.b64encode(payload).decode("ascii")
    assert entries and any(name.startswith("manifest/v1/") for name in entries)
    return entries


def park():
    folder = ARCHIVES / f"wait-{uuid4().hex[:12]}"
    folder.mkdir(mode=0o700, parents=True)
    account = API["credentials"]("retained-wait")
    image = _sandbox_image()
    with (
        patch.dict(API, credentials=lambda _: account),
        formal_space() as (browser, owner, db, gateway, store, server, *_),
    ):
        route = next(
            route
            for route, _ in gateway.broker._routes.values()
            if route.model == "first-model"
        )
        expert = publish(
            owner,
            SCOPE,
            gateway.broker,
            route,
            name="独立长等待验证",
            native_tools=["ask_user"],
            context_limit=8192,
        )
        root = expect(submit(browser, expert, message="请先向我确认地区"))["root_id"]
        freeze(owner, root)
        with patch.object(Handler, "chat", asks):
            ticket = sandbox_run(owner, db, gateway, store, root, "waiting")
        state = snapshot(browser, root)
        assert state["state"] == "waiting" and len(state["questions"]) == 1
        task = int(ticket.offer.message.task_id)
        assert (
            owner.execute(
                "SELECT 1 FROM active_leases WHERE holder=%s", (str(ticket.holder),)
            ).fetchone()
            is None
        )
        waiting = owner.execute(
            "SELECT created_at FROM question WHERE (scope_id,task_id,attempt_no)=(1,%s,1)",
            (task,),
        ).fetchone()[0]
        # Find this disposable cluster by its exact fixture label and PostgreSQL container name.
        name = os.environ["TEST_P112_BUCKET"]
        cid = subprocess.check_output(
            [
                "docker",
                "ps",
                "-q",
                "--filter",
                f"name=^{name}-5432$",
                "--filter",
                f"label=aet.p112={name}",
            ],
            text=True,
            timeout=20,
        ).strip()
        assert len(cid) in (12, 64)
        _dump_database(cid, folder / "database.dump")
        entries = _objects(store)
        (folder / "objects.json").write_text(
            json.dumps(entries, separators=(",", ":")), encoding="utf8"
        )
        record = {
            "root_id": root,
            "task_id": str(task),
            "waiting_at": waiting.isoformat(),
            "eligible_at": (waiting + timedelta(hours=24)).isoformat(),
            "active_ms_before": state["team_budget"]["elapsed"]["active_ms"],
            "runner_image": image,
            "model_port": server.server_port,
            "model_ref": str(route.ref),
            "credential_version": str(route.credential_version),
            "loopback_secret": server.secret,
            "account": account,
        }
        (folder / "resume.json").write_text(
            json.dumps(record, ensure_ascii=False), encoding="utf8"
        )
    emit(
        "parked",
        archive=folder.name,
        waiting_at=record["waiting_at"],
        eligible_at=record["eligible_at"],
        active_ms_before=record["active_ms_before"],
        object_count=len(entries),
        resources_released=True,
    )


@contextmanager
def same_peer(port, secret):
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        server.base = f"http://127.0.0.1:{port}/v1"
        server.model = "first-model"
        server.secret = secret
        server.context_limit = 8192
        server.book = []
        server.tokenizations = []
        server.scenario = "ok"
        server.delay = 0.1
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def _restore_database(owner, cid, path):
    with path.open("rb") as dump:
        subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                cid,
                "pg_restore",
                "-U",
                "postgres",
                "--clean",
                "--if-exists",
                "--exit-on-error",
                "--no-owner",
                "--no-acl",
                "--dbname=postgres",
            ],
            stdin=dump,
            check=True,
            timeout=60,
        )
    # The replay must use a build that understands the archived schema history.
    migrate(owner)


@contextmanager
def restore(folder, record):
    with (
        same_peer(record["model_port"], record["loopback_secret"]) as server,
        DB["cluster"]() as ids,
        DB["db"]() as owner,
    ):
        _restore_database(owner, ids[0], folder / "database.dump")
        # Process-local executor health from the old fixture is not restored.
        owner.execute("DELETE FROM executor WHERE expires_at<=clock_timestamp()")
        dsn = make_conninfo(
            host="127.0.0.1",
            port=os.environ["TEST_PG"],
            dbname="postgres",
            user="postgres",
            password=os.environ["POSTGRES_PASSWORD"],
        )
        auth = API["login_role"](owner, dsn, "identity")
        tasks = API["login_role"](owner, dsn, "tasks")
        owner.execute("CREATE ROLE aet_scheduler")
        password = uuid4().hex
        owner.execute(
            sql.SQL("CREATE ROLE aet_runner LOGIN PASSWORD {}").format(
                sql.Literal(password)
            )
        )
        for grant in ("scheduler", "checkpoint", "model", "runner"):
            owner.execute((ROOT / f"db/{grant}_grants.sql").read_text(encoding="utf8"))
        store = Store(DB["client"](), os.environ["TEST_P112_BUCKET"])
        for name, encoded in json.loads(
            (folder / "objects.json").read_text(encoding="utf8")
        ).items():
            store.put(name, base64.b64decode(encoded, validate=True))
        route = Connection(
            SCOPE,
            UUID(record["model_ref"]),
            "local-vllm",
            "first-model",
            "live",
            server.base + "/chat/completions",
            UUID(record["credential_version"]),
            True,
            False,
        )
        broker = Broker(
            "live",
            [(route, SecretStr(server.secret))],
            local_vllm_port=server.server_port,
        )
        settings = {
            "DATABASE_URL": auth,
            "TASK_DATABASE_URL": tasks,
            "TASK_ADMISSION_OPEN": "1",
            "AET_TEST_RUNNER_IMAGE": record["runner_image"],
        }
        runner_dsn = make_conninfo(dsn, user="aet_runner", password=password)
        with (
            patch.dict(os.environ, settings),
            patch.object(Handler, "reply", respond),
            API["client"]() as browser,
            psycopg.connect(runner_dsn, autocommit=True) as db,
        ):
            expect(browser.post(f"{BASE}/auth/login", json=record["account"]))
            yield browser, owner, db, Gateway(broker, timeout=30), store, server


def read_archive(folder):
    if folder.parent.parts[-2:] != (".runtime", "P3-04") or not folder.name.startswith(
        "wait-"
    ):
        raise ValueError("use a parked archive under .runtime/P3-04")
    return json.loads((folder / "resume.json").read_text(encoding="utf8"))


def verify(folder, *, smoke):
    record = read_archive(folder)
    ready = datetime.fromisoformat(record["eligible_at"])
    if not smoke and datetime.now(UTC) < ready:
        emit("too_early", eligible_at=ready.isoformat())
        return 2
    root = record["root_id"]
    with restore(folder, record) as (browser, owner, db, gateway, store, server):
        state = snapshot(browser, root)
        (question,) = state["questions"]
        instant = owner.execute("SELECT clock_timestamp()").fetchone()[0]
        wall = (instant - datetime.fromisoformat(record["waiting_at"])).total_seconds()
        assert (
            state["team_budget"]["elapsed"]["active_ms"] == record["active_ms_before"]
        )
        assert smoke or wall >= 86400
        assert state["state"] == "waiting"
        assert owner.execute("SELECT count(*) FROM active_leases").fetchone() == (0,)
        assert state["team_budget"]["attempts"][0]["retries_remaining"] == 3
        expect(
            browser.post(
                f"{BASE}/tasks/{root}/replies", json=reply_to(question), headers=key()
            )
        )
        ticket = sandbox_run(owner, db, gateway, store, root, "done")
        assert ticket.offer.lease_epoch == "2" and ticket.offer.message.attempt_no == 1
        assert ticket.offer.message.task_id == record["task_id"]
        done = snapshot(browser, root)
        assert done["state"] == "done" and not done["questions"]
        assert len(server.book) == 1 and "华北" in json.dumps(
            server.book[0], ensure_ascii=False
        )
    emit(
        "retained_wait_smoke" if smoke else "retained_wait_24h",
        archive=folder.name,
        waiting_at=record["waiting_at"],
        resumed_at=instant.isoformat(),
        real_wait_seconds=round(wall, 3),
        active_ms_before=record["active_ms_before"],
        active_ms_at_restore=state["team_budget"]["elapsed"]["active_ms"],
        waiting_slots=0,
        attempt=1,
        lease_epoch=2,
        additional_model_calls=1,
        status="SMOKE_PASS" if smoke else "PASS",
    )
    return 0


def main():
    parser = argparse.ArgumentParser()
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("park")
    check = modes.add_parser("verify")
    check.add_argument("archive", type=Path)
    check.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    if args.mode == "park":
        park()
        return 0
    return verify(args.archive.resolve(), smoke=args.smoke)


if __name__ == "__main__":
    raise SystemExit(main())
