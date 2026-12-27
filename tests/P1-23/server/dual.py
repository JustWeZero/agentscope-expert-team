"""Two real reads on one lease, controlled agent/model and disposable RustFS."""

import asyncio
import os
import runpy
import secrets
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-20/protocol")]
from peer import ARGS, Handler, peer

from app import runner, tools
from app.catalog.presets import publish
from app.checkpoints import Store
from app.models.broker import Broker, Connection
from app.models.gateway import Gateway
from app.models.protocol import TOOL
from app.scheduler import queue
from app.storage import Scope, migrate
from deploy.runner import guest

storage = runpy.run_path(str(ROOT / "tests/P1-12/lab.py"))
web = runpy.run_path(str(ROOT / "tests/P1-16/lab.py"))
slot = runpy.run_path(str(ROOT / "tests/P1-11/lab.py"))["slot"]
emit = storage["emit"]
SCOPE = Scope(1, 1, 1, 1)


@contextmanager
def session():
    original = Handler.chat

    def chat(self, generation, text, call, stream):
        service = self.server
        previous = [
            m for m in service.book[-1]["body"]["messages"] if m["role"] == "tool"
        ]
        if len(previous) == 1:
            text = "正在再次核对编号。"
            call = {
                "name": "read_record",
                "call_id": "call_" + uuid4().hex,
                "arguments": ARGS,
            }
        if len(previous) == 2:
            service.waiting.set()
            assert service.finish_gate.wait(40)
        original(self, generation, text, call, stream)

    with (
        storage["cluster"](),
        storage["db"]() as admin,
        peer() as model,
        patch.object(Handler, "chat", chat),
    ):
        model.finish_gate, model.waiting = Event(), Event()
        model.finish_gate.set()
        from tests.migration_checks import migration_names
        installed = migrate.migrate(admin)
        assert installed == migration_names(migrate.MIGRATIONS)
        assert "0025_recovery.sql" in installed
        dsn = make_conninfo(
            host="127.0.0.1",
            port=os.environ["TEST_PG"],
            dbname="postgres",
            user="postgres",
            password=os.environ["POSTGRES_PASSWORD"],
        )
        auth = web["role"](admin, dsn, "aet_identity", "identity_grants.sql")
        tasks = web["role"](admin, dsn, "aet_tasks", "task_grants.sql")
        admin.execute("CREATE ROLE aet_scheduler")
        drive = web["role"](admin, dsn, "aet_runner", "scheduler_grants.sql")
        for grant in ("checkpoint", "model", "runner"):
            admin.execute((ROOT / f"db/{grant}_grants.sql").read_text("utf8"))
        key = secrets.token_urlsafe(32)
        credentials = {
            "email": "dual@example.test",
            "password": "A7" + secrets.token_hex(16),
        }
        with (
            patch.dict(os.environ, TASK_DATABASE_URL=tasks, TASK_ADMISSION_OPEN="1"),
            web["setup_lab"].server(auth, key) as url,
            web["client"](url) as user,
            psycopg.connect(drive, autocommit=True) as db,
        ):
            assert (
                user.post(
                    "auth/setup", json=credentials | {"setup_key": key}
                ).status_code
                == 201
            )
            admin.execute("INSERT INTO queue_policy VALUES(1,1,true,20,1,'sandbox')")
            holder = slot(admin)
            route = Connection(
                SCOPE,
                uuid4(),
                "fixture",
                model.model,
                "controlled",
                model.base + "/chat/completions",
                uuid4(),
                True,
                False,
            )
            broker = Broker("controlled", [(route, SecretStr(model.secret))])
            gateway = Gateway(broker, timeout=65)
            model.number = str(10_000_000 + secrets.randbelow(90_000_000))
            expert = publish(
                admin,
                SCOPE,
                broker,
                route,
                tools=[(TOOL, {"short": model.number})],
                context_limit=8192,
            )
            model.expert = expert
            store = Store(storage["client"](), os.environ["TEST_P112_BUCKET"])

            def run(*, read_concurrency=1, expected_reads=2, expected_state="done"):
                offer = queue.scan(db, holder)
                assert offer and offer.message.binding_ref == expert.binding_ref
                ticket = queue.claim(db, holder, offer, timedelta(seconds=120))
                assert ticket and queue.apply(db, holder, ticket, "start")
                execute(
                    db,
                    ticket,
                    gateway,
                    store,
                    holder,
                    read_concurrency,
                    expected_reads,
                    expected_state,
                )

            try:
                yield url, credentials, user, admin, store, db, model, run
            finally:
                model.finish_gate.set()


def execute(
    db, ticket, gateway, store, owner, read_concurrency, expected_reads, expected_state
):
    class Pool:
        holder = owner

        def __init__(self):
            self.hello = {"interval": 10}

        def call(self, action, **args):
            if action == "open":
                return 1, None
            if action == "release":
                return
            if action == "renew":
                assert queue.apply(db, owner, ticket, "renew")
                return
            args.pop("handle")
            return executor.submit(dispatch, {"op": action, **args}).result()

    def serve(report, delegate):
        nonlocal dispatch
        dispatch = delegate
        assert report["agentscope"] == "2.0.13"
        state = asyncio.run(
            runner.execute(
                Pool(), db, gateway, store, ticket, read_concurrency=read_concurrency
            )
        )
        assert state == expected_state, state

    dispatch = None
    with (
        ThreadPoolExecutor(1) as executor,
        patch.object(guest, "usage", dict),
        patch.object(guest, "serve", serve),
        patch.dict(os.environ, OPENBLAS_NUM_THREADS="1"),
        patch.object(tools, "lookup", wraps=tools.lookup) as reads,
    ):
        guest.agent_session({})
        assert reads.call_count == expected_reads


def check():
    with session() as (_, _, user, admin, store, db, model, run):
        result = user.post(
            "tasks",
            headers={"Idempotency-Key": "dual"},
            json={
                "command": "submit",
                "message": "查两次编号并返回八位数字。",
                "resource_id": str(model.expert.resource_id),
                "version": model.expert.version,
            },
        )
        assert result.status_code == 200, result.text
        path = "conversations/" + result.json()["conversation_id"]
        start = user.get(path).json()
        model.finish_gate.clear()
        with ThreadPoolExecutor(1) as threads:
            job = threads.submit(run)
            try:
                while not model.waiting.wait(0.2):
                    if job.done():
                        job.result()
                current = user.get(path).json()
                assert current["state"] == "active" and current["answer"] is None
                page = user.get(
                    path + "/events", params={"after": start["cursor"]}
                ).json()
                tool_events = [
                    item for item in page["events"] if item["kind"].startswith("tool.")
                ]
                assert [item["kind"] for item in tool_events] == [
                    "tool.started",
                    "tool.delta",
                    "tool.finished",
                ] * 2
                assert [item["step_no"] for item in tool_events] == [2, 2, 2, 4, 4, 4]
                assert len({item["call_ref"] for item in tool_events}) == 2
                emit(
                    "active",
                    state=current["state"],
                    answer=current["answer"],
                    events=tool_events,
                )
            finally:
                model.finish_gate.set()
            job.result()
        assert len(model.book) == 3
        final = user.get(path).json()
        assert final["state"] == "done" and final["answer"] == model.number
        assert admin.execute(
            "SELECT count(*),count(DISTINCT lease_epoch) FROM model_call"
        ).fetchone() == (3, 1)
        assert admin.execute(
            "SELECT count(*),count(consumed_by) FROM tool_call"
        ).fetchone() == (2, 2)
        emit(
            "final",
            posts=3,
            reads=2,
            answer=final["answer"],
            activity=final["activity"],
        )
        assert user.delete(path).status_code == 204
        assert admin.execute("SELECT count(*) FROM checkpoint").fetchone() == (0,)
        assert admin.execute("SELECT count(*) FROM stored_object").fetchone() == (0,)
        assert [
            a["kind"] for a in final["activity"] if a["kind"].startswith("tool.")
        ] == [
            "tool.started",
            "tool.finished",
        ] * 2
        before = store.client.list_objects_v2(Bucket=store.bucket)["KeyCount"]
        stop = Event()
        pool = SimpleNamespace(claim=lambda: None, proc=SimpleNamespace(poll=stop.set))
        runner.serve(pool, db, None, store, stop, None)
        assert before and not store.sweep(db)
        assert not store.client.list_objects_v2(Bucket=store.bucket)["KeyCount"]
        emit("PASS", removed=before, retained=0)


if __name__ == "__main__":
    check()
