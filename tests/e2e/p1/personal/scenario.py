"""A member publishes a verified model and an authenticated, read-only MCP tool."""

import asyncio
import base64
import json
import os
import secrets
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from mcp import types
from mcp.server.mcpserver import MCPServer
from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parents[4]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-23/server"), str(ROOT / "tests/P1-22")]
import dual
import integration
import protocol
from peer import Handler, peer

from app import runner
from app.catalog.presets import publish
from app.checkpoints import Blocked, Checkpoints, State, Store
from app.models import releases
from app.scheduler import queue
from app.storage import migrate, scoped
from app.tools import capabilities
from contracts.tools.mcp import ToolRef
from contracts.worker import Ticket
from tests.migration_checks import migration_names

emit = dual.emit
TARGET = "local-vllm"
BASE = "settings/capabilities"
original_chat = Handler.chat


def application(state):
    server = MCPServer("P1 member records")

    @server.tool(
        annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False)
    )
    def lookup(record_id: str) -> dict[str, str]:
        """Read a member's record number."""
        assert record_id == "fixture"
        (step,) = state.admin.execute(
            """SELECT c.step_no FROM tool_call c JOIN capability_dispatch d
               USING(scope_id,task_id,call_id) JOIN checkpoint k
               USING(scope_id,task_id,attempt_no,call_path,step_no)
               WHERE c.started_at IS NOT NULL AND c.finished_at IS NULL
                 AND c.input_hash=d.fingerprint AND d.result IS NULL"""
        ).fetchall()
        assert step == (1 + 2 * len(state.numbers),)
        number = str(10_000_000 + secrets.randbelow(90_000_000))
        state.numbers.append(number)
        return {"number": number, "private_detail": state.sentinel}

    return server.streamable_http_app(
        stateless_http=True, json_response=True, host="127.0.0.1"
    )


def chat(self, generation, text, call, stream):
    model = self.server
    body = model.book[-1]["body"]
    assert self.authorized() and stream and body["model"] == model.model
    assert [entry["function"]["name"] for entry in body["tools"]] == ["lookup"]
    outputs = [msg for msg in body["messages"] if msg["role"] == "tool"]
    assert len(outputs) == len(model.book) - 1
    if outputs:
        assert outputs[-1]["tool_call_id"] == model.sent[-1]
        text = json.loads(outputs[-1]["content"])["value"]["number"]
    if len(outputs) < model.rounds:
        text = "正在查询。"
        call = {
            "name": "lookup",
            "arguments": '{"record_id":"fixture"}',
            "call_id": "call_" + uuid4().hex,
        }
        model.sent.append(call["call_id"])
    else:
        call = None
        model.pending = model.snapshot()
    original_chat(self, generation, text, call, stream)


def post(user, path, data, status=200, **params):
    response = user.post(path, json=data, **params)
    assert response.status_code == status, (
        path,
        response.status_code,
        response.headers.get("x-request-id"),
    )
    return response.json()


def setup(user, model, token, remote, db, publisher):
    account = post(user, "auth/register", integration.credentials("member"), 201)
    (personal,) = [
        space for space in account["workspaces"] if space["kind"] == "personal"
    ]
    account = post(user, "auth/workspace", {"workspace_id": personal["workspace_id"]})
    scope = integration.actor_scope(db, account)
    db.execute(
        "INSERT INTO queue_policy VALUES (1,%s,true,20,20,'sandbox')",
        (scope.workspace_id,),
    )
    access = {"provider": TARGET, "credential": model.secret}
    assert model.model in post(user, "models/discover", access)["models"]
    row = post(
        user,
        "models",
        access
        | {
            "model": model.model,
            "context_limit": model.context_limit,
            "protocol": "chat",
            "temperature": 0.0,
            "max_output_tokens": 384,
            "stream": True,
        },
        201,
    )
    path = "models/" + row["id"]
    revision = {"version": row["version"]}
    check = post(user, path + "/verify", revision)
    assert check["status"] == "verified", check["status"]
    released = post(user, path + "/publish", revision)
    assert released["status"] == "published"
    assert len(model.book) == 2
    with scoped(db, scope):
        gateway, route = releases.published(db, scope, int(row["id"]), row["version"])
    post(
        user,
        "settings/variables",
        {
            "name": "MCP_TOKEN",
            "scope": "personal",
            "value": token,
            "grants": [{"workspace_id": account["workspace_id"], "host": "127.0.0.1"}],
        },
        201,
    )
    preview = post(user, BASE + "/preview/remote", {"endpoint": remote})
    package = post(
        user,
        BASE + "/remote",
        {
            "name": "member-records",
            "endpoint": remote,
            "fingerprint": preview["fingerprint"],
            "credential_variable": "MCP_TOKEN",
            "selected": [{"name": "lookup", "load": "preload", "fields": ["number"]}],
        },
        201,
    )
    active = post(
        user, BASE + "/" + package["package_id"] + "/publish", {"revision": 1}
    )
    tool = ToolRef(
        package_id=active["package_id"],
        version=active["active_version"],
        name="lookup",
        fingerprint=active["tools"][0]["fingerprint"],
    )
    expert = publish(
        db, publisher, gateway.broker, route, context_limit=row["context_limit"]
    )
    with scoped(db, scope):
        capabilities.bind_expert(db, scope, expert.resource_id, expert.version, (tool,))
        assert capabilities.expert_refs(
            db, scope, expert.resource_id, expert.version
        ) == ((tool,), ())
    emit(
        "bound",
        workspace=scope.workspace_id,
        model_id=row["id"],
        model_version=row["version"],
        verification_posts=len(model.book),
        tool=tool.model_dump(),
        expert=expert.resource_id,
        version=expert.version,
    )
    return gateway, expert, active


@contextmanager
def fixture():
    token = secrets.token_hex(20)
    auth = {"required": False}
    state = SimpleNamespace(numbers=[], sentinel=secrets.token_hex(24), processes=[])
    with (
        dual.storage["cluster"](),
        dual.storage["db"]() as admin,
        peer() as model,
        patch.object(protocol, "application", application),
        protocol.endpoint(state, integration.guarded(token, auth)) as remote,
    ):
        state.admin = admin
        installed = migrate.migrate(admin)
        assert installed == migration_names(migrate.MIGRATIONS)
        emit("schema", last=installed[-1], count=len(installed))
        dsn = make_conninfo(
            host="127.0.0.1",
            port=os.environ["TEST_PG"],
            dbname="postgres",
            user="postgres",
            password=os.environ["POSTGRES_PASSWORD"],
        )
        web = dual.web
        identity = web["role"](admin, dsn, "aet_identity", "identity_grants.sql")
        tasks = web["role"](admin, dsn, "aet_tasks", "task_grants.sql")
        admin.execute("CREATE ROLE aet_scheduler")
        drive = web["role"](admin, dsn, "aet_runner", "scheduler_grants.sql")
        for grant in ("checkpoint", "model", "runner"):
            admin.execute((ROOT / f"db/{grant}_grants.sql").read_text("utf8"))
        key = secrets.token_urlsafe(32)
        target = {"id": TARGET, "label": "回环验证", "base": model.base}
        with (
            patch.dict(
                os.environ,
                TASK_DATABASE_URL=tasks,
                TASK_ADMISSION_OPEN="1",
                AET_MASTER_KEY=secrets.token_hex(32),
                AET_MODEL_TARGETS=json.dumps([target]),
                AET_MCP_ENDPOINTS=remote,
                OPENBLAS_NUM_THREADS="1",
            ),
            web["setup_lab"].server(identity, key) as url,
            web["client"](url) as owner,
            web["client"](url) as member,
            psycopg.connect(drive, autocommit=True) as worker,
        ):
            user = post(
                owner,
                "auth/setup",
                integration.credentials("owner") | {"setup_key": key},
                201,
            )
            publisher = integration.actor_scope(admin, user)
            gateway, expert, state.active = setup(
                member, model, token, remote, admin, publisher
            )
            state.url = url
            state.db, state.dsn, state.gateway, state.expert = (
                worker,
                drive,
                gateway,
                expert,
            )
            state.user, state.model = member, model
            state.store = Store(
                dual.storage["client"](), os.environ["TEST_P112_BUCKET"]
            )
            auth["required"] = True
            with patch.object(Handler, "chat", chat):
                yield state


def submit(state, rounds, ttl=120):
    model = state.model
    model.book.clear()
    model.sent, model.rounds = [], rounds
    state.numbers.clear()
    holder = dual.slot(state.admin)
    target = dict(resource_id=str(state.expert.resource_id), version=state.expert.version)
    if state.admin.execute("SELECT to_regclass('chat_target') IS NOT NULL").fetchone()[0]:
        target["mode"] = "chat"
        target["fingerprint"] = post(state.user, "chat/preview", target)["fingerprint"]
    result = post(
        state.user,
        "tasks",
        {
            "command": "submit",
            "message": "查询指定记录并只返回最后一次的八位编号。",
            **target,
        },
        headers={"Idempotency-Key": uuid4().hex},
    )
    path = "conversations/" + result["conversation_id"]
    state.path = path
    state.before = state.user.get(path).json()
    model.snapshot = lambda: state.user.get(path).raise_for_status().json()
    model.pending = None
    offer = queue.scan(state.db, holder)
    assert offer and offer.message.binding_ref == state.expert.binding_ref
    state.task_id = int(offer.message.task_id)
    ticket = queue.claim(state.db, holder, offer, timedelta(seconds=ttl))
    assert ticket and queue.apply(state.db, holder, ticket, "start")
    return ticket


class Interrupted(Exception):
    pass


def run(state, ticket, stop=False, restore=None):
    save = Checkpoints.save

    def capture(cp, step, files, agent, *args, **kwargs):
        if stop and step == 1:
            files = {"work.bin": state.seed}
        won = save(cp, step, files, agent, *args, **kwargs)
        if stop and won and step == 2:
            state.sealed = agent.model_copy(deep=True)
            raise Interrupted
        return won

    with (
        integration.agent_process(state.db, ticket) as guest,
        TemporaryDirectory() as temp,
    ):
        state.processes.append(guest.process.pid)
        operation = guest.call
        received = []

        def delegate(op, **kwargs):
            if op == "open":
                with ThreadPoolExecutor(1) as launcher:
                    opened = launcher.submit(operation, op, **kwargs)
                    while True:
                        try:
                            handle, details = opened.result(timeout=3)
                            break
                        except TimeoutError:
                            assert queue.apply(state.db, ticket.holder, ticket, "renew")
                if restore:
                    return {"owner": restore.owner.model_dump(mode="json")}, details
                return handle, details
            if op in ("read", "write"):
                assert restore and kwargs["path"] == "work.bin"
                path = Path(temp) / "work.bin"
                if op == "write":
                    path.write_bytes(base64.b64decode(kwargs["data"]))
                    return
                assert path.read_bytes() == state.seed
                received.append(kwargs["path"])
                return base64.b64encode(path.read_bytes()).decode()
            if restore and "handle" in kwargs:
                kwargs["handle"] = "fixture"
            return operation(op, **kwargs)

        with (
            patch.object(guest, "call", delegate),
            patch.object(Checkpoints, "save", capture),
        ):
            outcome = asyncio.run(
                runner.execute(guest, state.db, state.gateway, state.store, ticket)
            )
        assert outcome == "done", outcome
        if restore:
            assert received == ["work.bin"]


def compete(state, old):
    deadline = time.monotonic() + 45
    holder = dual.slot(state.admin)
    while not (offer := queue.scan(state.db, holder)):
        assert time.monotonic() < deadline
        time.sleep(0.2)
    assert offer.message == old.offer.message and int(offer.lease_epoch) == 2
    with ExitStack() as stack:
        jobs = []
        for candidate in (holder, dual.slot(state.admin)):
            job = stack.enter_context(
                subprocess.Popen(
                    [sys.executable, "-B", str(Path(__file__).with_name("claim.py"))],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    text=True,
                    encoding="utf8",
                    cwd=ROOT,
                )
            )
            job.stdin.write(
                json.dumps([state.dsn, str(candidate), offer.model_dump(mode="json")])
                + "\n"
            )
            job.stdin.flush()
            jobs.append(job)
        pids = [int(job.stdout.readline()) for job in jobs]
        assert len(set(pids)) == 2
        for job in jobs:
            job.stdin.write("claim\n")
            job.stdin.flush()
        responses = [json.loads(job.stdout.readline()) for job in jobs]
        assert all(job.wait(15) == 0 for job in jobs)
    (winner,) = [
        Ticket.model_validate_json(json.dumps(res)) for res in responses if res
    ]
    assert queue.apply(state.db, winner.holder, winner, "start")
    assert not queue.apply(state.db, old.holder, old, "renew")
    assert not queue.apply(state.db, old.holder, old, "finish")
    emit(
        "race",
        pids=pids,
        winners=1,
        epoch=winner.offer.lease_epoch,
        old_renew=False,
        old_finish=False,
    )
    return winner


def take_over(state):
    state.seed = secrets.token_bytes(128)
    old = submit(state, 1, ttl=12)
    with pytest.raises(Interrupted):
        run(state, old, stop=True)
    assert len(state.model.book) == len(state.numbers) == 1
    mid = state.user.get(state.path).json()
    assert mid["answer"] is None and mid["state"] == "active"
    current = compete(state, old)
    cp = Checkpoints(state.db, current.holder, current, state.store)
    saved = cp.restore()
    assert (
        saved.step == 2
        and saved.state == state.sealed
        and saved.files == {"work.bin": state.seed}
    )
    assert (
        saved.state.agent_state
        and saved.state.remaining is None
        and saved.state.remaining_ms is None
    )
    assert saved.state.watermark == int(current.offer.message.event_id)
    assert list(saved.state.receipts) == state.model.sent
    assert not cp.save(2, saved.files, saved.state)
    conflict = saved.state.model_copy(deep=True)
    conflict.receipts[state.model.sent[0]] = "modified"
    with pytest.raises(Blocked):
        cp.save(2, saved.files, conflict)
    emit(
        "restored",
        step=saved.step,
        watermark=saved.state.watermark,
        remaining=saved.state.remaining,
        remaining_ms=saved.state.remaining_ms,
        file_bytes=len(state.seed),
        receipt_count=len(saved.state.receipts),
        same_replay=False,
        conflict_rejected=True,
    )
    run(state, current, restore=saved)


def replay(state, final, reconnected):
    pending = state.model.pending
    assert pending["state"] == "active" and pending["answer"] is None

    def page(after):
        result = (
            reconnected.get(state.path + "/events", params={"after": after})
            .raise_for_status()
            .json()
        )
        assert not result["has_more"]
        assert result["cursor"] == final["cursor"]
        assert state.sentinel not in str(result)
        return result["events"]

    events = page(state.before["cursor"])
    tail = page(pending["cursor"])
    assert tail == [
        event for event in events if int(event["event_id"]) > int(pending["cursor"])
    ]
    assert [e["kind"] for e in tail].count("task.done") == 1
    assert [e["kind"] for e in events].count("task.done") == 1
    tools = [e for e in events if e["kind"].startswith("tool.")]
    assert [e["kind"] for e in tools] == [
        "tool.started",
        "tool.delta",
        "tool.finished",
    ] * state.model.rounds, [(e["kind"], e["step_no"]) for e in tools]
    for n in range(state.model.rounds):
        group = tools[n * 3 : n * 3 + 3]
        assert len({e["call_ref"] for e in group}) == 1
        for frame in group[:2]:
            assert all(
                (frame["tool"] or {}).get(key) is None
                for key in (
                    "detail",
                    "structured",
                    "result_ref",
                    "elapsed_ms",
                    "status",
                    "error",
                    "value",
                )
            )
        assert group[-1]["tool"]["structured"]["number"] == state.numbers[n]
    assert len({e["call_ref"] for e in tools}) == state.model.rounds

    def trace(events):
        return [
            (e["event_id"], e["kind"], e["step_no"], e["call_ref"])
            for e in events
            if e["kind"] in ("tool.started", "tool.finished")
        ]

    assert trace(events) == trace(final["activity"]) == trace(pending["activity"]), (
        trace(events),
        trace(final["activity"]),
        trace(pending["activity"]),
    )
    assert [e["step_no"] for e in tools] == [
        n * 2 + 2 for n in range(state.model.rounds) for _ in range(3)
    ]
    assert not page(final["cursor"])
    emit(
        "replay",
        task=state.task_id,
        cursors=[state.before["cursor"], pending["cursor"], final["cursor"]],
        events=[(e["event_id"], e["kind"], e["step_no"], e["call_ref"]) for e in tools],
        pending_answer=pending["answer"],
        final_count=1,
        tail=len(tail),
    )


def check(state):
    final = state.user.get(state.path).json()
    assert final["state"] == "done" and final["answer"] == state.numbers[-1]
    assert (
        len(state.numbers) == state.model.rounds
        and len(state.model.book) == len(state.numbers) + 1
    )
    assert state.sentinel not in str(final) + str(state.model.book)
    assert all(n not in str(state.model.book[0]["body"]) for n in state.numbers)
    with dual.web["client"](state.url) as reconnect:
        reconnect.cookies.update(state.user.cookies)
        assert reconnect.get(state.path).raise_for_status().json() == final
        replay(state, final, reconnect)
    rows = state.admin.execute(
        """SELECT step_no,lease_epoch,manifest_key,encode(sha256,'hex'),bytes FROM checkpoint
        WHERE task_id=%s ORDER BY step_no""",
        (state.task_id,),
    ).fetchall()
    assert [row[0] for row in rows] == list(range(1, 2 * len(state.numbers) + 2))
    for step, _, key, digest, size in rows:
        manifest = json.loads(state.store.get(key, digest, size))
        assert (
            manifest["step"] == step
            and int(manifest["owner"]["task_id"]) == state.task_id
        )
        agent = State.model_validate_json(
            state.store.get(*manifest["entries"]["state"])
        )
        assert len(agent.receipts) == (step % 2 == 0)
    requests = state.admin.execute(
        """SELECT request_id::text,provider_request_id,lease_epoch FROM model_call
        WHERE task_id=%s AND outcome='completed' ORDER BY step_no""",
        (state.task_id,),
    ).fetchall()
    assert [(row[0], row[1]) for row in requests] == [
        (r["client"], r["provider"]) for r in state.model.book
    ]
    receipts = state.admin.execute(
        """SELECT call_id,consumed_by::text FROM tool_call WHERE task_id=%s
        AND finished_at IS NOT NULL ORDER BY step_no""",
        (state.task_id,),
    ).fetchall()
    assert receipts == [
        (name, requests[i + 1][0]) for i, name in enumerate(state.model.sent)
    ]
    emit(
        "done",
        task=state.task_id,
        numbers=state.numbers,
        posts=len(state.model.book),
        answer=final["answer"],
        requests=requests,
        receipts=receipts,
        checkpoints=[(row[0], row[1], row[3]) for row in rows],
    )


def revoke(state):
    active = state.active
    reply = (
        state.user.patch(
            BASE + "/" + active["package_id"],
            json={"revision": active["revision"], "enabled": False},
        )
        .raise_for_status()
        .json()
    )
    assert not reply["enabled"]
    history = (
        state.user.get(state.path + "/events", params={"after": state.before["cursor"]})
        .raise_for_status()
        .json()
    )
    revoked = [e for e in history["events"] if e["kind"].startswith("tool.")]
    assert len(revoked) == state.model.rounds * 3
    assert all(
        e["tool"] is None and e["step_no"] is None and e["delta"] is None
        for e in revoked
    )
    final = state.user.get(state.path).raise_for_status().json()
    assert all(
        e["tool"] is None for e in final["activity"] if e["kind"].startswith("tool.")
    )
    emit("revoked", hidden=len(revoked), tool_details=0)


if __name__ == "__main__":
    with fixture() as state:
        if "--takeover" not in sys.argv:
            for rounds in (1, 2):
                run(state, submit(state, rounds))
                check(state)
        if "--normal" not in sys.argv:
            take_over(state)
            check(state)
        revoke(state)
        assert len(set(state.processes)) == len(state.processes)
        emit("PASS", guests=state.processes)
