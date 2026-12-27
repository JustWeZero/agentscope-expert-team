"""Formal instance lifecycle through PostgreSQL, the runner and a loopback model."""

import asyncio
import base64
import json
import os
import runpy
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
from controls import API, BASE, ROOT, SCOPE, action, expect, key, snapshot, submit
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

from app import runner
from app.catalog.presets import publish
from app.checkpoints import Store
from app.models.broker import Broker, Connection
from app.models.gateway import Gateway
from app.runner import tools as runner_tools
from app.scheduler import queue
from app.storage.migrate import migrate
from deploy.runner import guest

sys.path.insert(0, str(ROOT / "tests/P1-20/protocol"))
from peer import Handler, peer

LOCAL = runpy.run_path(str(ROOT / "tests/P2-04/server/trials.py"))
DB = runpy.run_path(str(ROOT / "tests/P1-12/lab.py"))


def emit(case, **evidence):
    print(json.dumps({"case": case, **evidence}, ensure_ascii=False), flush=True)


def respond(self):
    data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
    assert self.authorized()
    if self.path == "/tokenize":
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.send({"count": 256, "max_model_len": 8192}, document=True)
        return
    self.server.book.append(data)
    messages = data["messages"]
    turn = next(
        message["content"]
        for message in reversed(messages)
        if message["role"] == "user"
    )
    if "明确拒绝" in turn:
        self.send_response(422)
        self.end_headers()
        return
    self.send_response(200)
    self.send_header("Content-Type", "text/event-stream")
    self.end_headers()
    if "断流未知" in turn:
        return
    self.server.model = data["model"]
    call = None
    if data.get("tools") and "触发工具" in messages[-1]["content"] and not any(
        m["role"] == "tool" for m in messages
    ):
        call = {
            "name": "calculate",
            "call_id": "local_" + uuid4().hex,
            "arguments": '{"expression":"2+3"}',
        }
    self.chat("gen_" + uuid4().hex, "受控任务完成。", call, data["stream"])


def run(db, owner, gateway, store, root_id, expected):
    holder = LOCAL["register_slot"](owner)
    dispatch = None
    released = False

    def guest_loop():
        loop = asyncio.new_event_loop()

        def handle_exception(loop, details):
            # In production, release kills the guest with its model reply suspended.
            if (
                released
                and expected != "done"
                and (
                    details.get("message")
                    == "unhandled exception during asyncio.run() shutdown"
                    and type(details.get("exception")) is ValueError
                    and details["task"].get_coro().__qualname__
                    == "agent_session.<locals>.drive"
                )
            ):
                return
            loop.default_exception_handler(details)

        loop.set_exception_handler(handle_exception)
        return loop

    class Slot:
        def __init__(self):
            self.holder = holder
            self.hello = {"interval": 10}
            self.proc = SimpleNamespace(poll=lambda: 0)

        def claim(self):
            offer = queue.scan(db, holder)
            assert offer and offer.message.root_id == root_id
            ticket = queue.claim(db, holder, offer, timedelta(seconds=120))
            assert ticket and queue.apply(db, holder, ticket, "start")
            return ticket

        def call(self, action, **args):
            nonlocal released
            if action == "open":
                return 1, None
            if action == "release":
                released = True
                return None
            if action == "renew":
                from contracts.worker import Ticket

                assert queue.apply(
                    db,
                    holder,
                    Ticket.model_validate_json(json.dumps(args["ticket"])),
                    "renew",
                )
                return None
            args.pop("handle")
            return threads.submit(dispatch, {"op": action, **args}).result()

    def serve(report, delegate):
        nonlocal dispatch
        dispatch = delegate
        assert report["agentscope"] == "2.0.13"
        result = runner.run_once(Slot(), db, gateway, store)
        assert result["outcome"] == expected, result

    with (
        ThreadPoolExecutor(1) as threads,
        patch.object(guest, "usage", dict),
        patch.object(guest, "serve", serve),
        patch.dict(os.environ, OPENBLAS_NUM_THREADS="1"),
        patch.object(
            asyncio, "Runner", lambda: asyncio.runners.Runner(loop_factory=guest_loop)
        ),
    ):
        guest.agent_session({})


def attach(browser, expert, marker):
    upload = expect(
        browser.post(
            f"{BASE}/chat/attachments",
            json={
                "resource_id": str(expert.resource_id),
                "version": expert.version,
                "name": "input.txt",
                "mime": "text/plain",
                "content": base64.b64encode(marker.encode()).decode(),
            },
        ),
        201,
    )
    return {
        "draft_id": upload["draft_id"],
        "attachments": [{"file_id": upload["file_id"], "version": upload["version"]}],
    }


def followups(browser, owner, db, gateway, store, server, expert):
    first = expect(
        submit(
            browser,
            expert,
            message="触发工具",
            target_extra=attach(browser, expert, "附件甲-独立"),
        )
    )
    root, conversation = first["root_id"], first["conversation_id"]
    second = expect(
        submit(
            browser,
            expert,
            conversation=conversation,
            instance={"mode": "new"},
            message="只看附件乙",
            target_extra=attach(browser, expert, "附件乙-独立"),
        )
    )
    before_revision = snapshot(browser, second["root_id"])
    expect(
        browser.post(
            f"{BASE}/tasks/{second['root_id']}/revise",
            headers=key(),
            json={
                **action(before_revision, "revise"),
                "message": "按修订目标查看附件乙",
            },
        )
    )
    worker = runner_tools._publish
    observed = False

    def while_tool_completes(turn, *args, **kwargs):
        nonlocal observed
        if turn.msg.root_id == root and not observed:
            observed = True
            current = snapshot(browser, root)
            for command, path, text in (
                ("guide", "guides", "金额用万元展示"),
                ("follow_up", "follow-ups", "做完再比较去年"),
            ):
                receipt = expect(
                    browser.post(
                        f"{BASE}/tasks/{root}/{path}",
                        headers=key(),
                        json={**action(current, command), "message": text},
                    )
                )
                assert receipt["state"] == "queued"
        return worker(turn, *args, **kwargs)

    with patch.object(runner_tools, "_publish", while_tool_completes):
        run(db, owner, gateway, store, root, "done")
    assert observed
    original = snapshot(browser, root)
    guide, follow = original["inputs"]
    assert guide["state"] == follow["state"] == "applied" and follow["child_root_id"]
    assert len(server.book) == 2
    first_wire, second_wire = [json.dumps(it, ensure_ascii=False) for it in server.book]
    assert "金额用万元展示" not in first_wire and "金额用万元展示" in second_wire
    assert "做完再比较去年" not in first_wire + second_wire
    assert "附件甲-独立" in first_wire and "附件乙-独立" not in first_wire + second_wire
    child = follow["child_root_id"]
    assert snapshot(browser, child)["instance_id"] == original["instance_id"]
    revised = snapshot(browser, second["root_id"])
    assert (
        revised["instance_id"]
        == before_revision["instance_id"]
        != original["instance_id"]
    )
    assert revised["revision_no"] == before_revision["revision_no"] + 1
    run(db, owner, gateway, store, second["root_id"], "done")
    other_wire = json.dumps(server.book[2], ensure_ascii=False)
    assert "按修订目标查看附件乙" in other_wire and "只看附件乙" not in other_wire
    assert "附件乙-独立" in other_wire and "附件甲-独立" not in other_wire
    run(db, owner, gateway, store, child, "done")
    assert "做完再比较去年" in json.dumps(server.book[3], ensure_ascii=False)
    assert owner.execute(
        "SELECT count(*) FROM root_task WHERE conversation_id=%s", (int(conversation),)
    ).fetchone() == (3,)
    emit(
        "guidance_follow_up",
        root_preserved=True,
        guide_model_requests=1,
        follow_up_new_roots=1,
        files_isolated=True,
        revision_preserves_file=True,
    )


def failures(browser, owner, db, gateway, store, server, first, second):
    def missing():
        return expect(submit(browser, first, message="暂时连接不可达"))["root_id"]

    initial = expect(submit(browser, first, message="暂时连接不可达"))
    root = initial["root_id"]
    before = len(server.book)
    with patch.object(
        gateway,
        "_request",
        side_effect=httpx.ConnectTimeout("synthetic pre-send connect timeout"),
    ):
        run(db, owner, gateway, store, root, "model_unavailable")
    old = snapshot(browser, root)
    assert (
        len(server.book) == before and old["blocked"]["code"] == "pre_send_unavailable"
    )
    assert old["retry_remaining"] == 3 and old["attempts"][0]["state"] == "failed"
    payload = action(old, "retry")
    occupied = expect(
        submit(
            browser,
            first,
            conversation=initial["conversation_id"],
            instance={"mode": "reuse", "id": old["instance_id"]},
            message="同实例的新任务",
        )
    )["root_id"]
    assert not snapshot(browser, root)["allowed_actions"]
    expect(
        browser.post(f"{BASE}/tasks/{root}/retry", json=payload, headers=key()),
        409,
        "instance_busy",
    )
    expect(
        browser.post(
            f"{BASE}/tasks/{occupied}/cancel",
            json=action(snapshot(browser, occupied), "cancel"),
            headers=key(),
        )
    )
    expect(browser.post(f"{BASE}/tasks/{root}/retry", json=payload, headers=key()))
    retried = snapshot(browser, root)
    assert (
        retried["revision_no"] == old["revision_no"]
        and retried["task"]["task_id"] == old["task"]["task_id"]
    )
    assert retried["task"]["attempt_no"] == 2 and retried["retry_remaining"] == 2
    run(db, owner, gateway, store, root, "done")
    assert len(server.book) == before + 1 and server.book[-1]["model"] == "first-model"
    rows = owner.execute(
        """SELECT attempt_no,outcome,retry_safe,retry_of IS NOT NULL FROM model_call
        WHERE task_id=%s ORDER BY attempt_no""",
        (int(old["task"]["task_id"]),),
    ).fetchall()
    assert rows == [
        (1, "pre_send_unavailable", True, False),
        (2, "completed", False, True),
    ], rows
    assert owner.execute(
        "SELECT used FROM execution_budget WHERE task_id=%s",
        (int(old["task"]["task_id"]),),
    ).fetchone() == (2,)

    for message, outcome, source_outcome in (
        ("断流未知", "model_unknown", "missing_terminal"),
        ("明确拒绝", "model_unavailable", "upstream_rejected"),
    ):
        denied = expect(submit(browser, first, message=message))["root_id"]
        run(db, owner, gateway, store, denied, outcome)
        failed = snapshot(browser, denied)
        assert failed["blocked"]["code"] == outcome and not failed["allowed_actions"]
        assert owner.execute(
            "SELECT outcome,retry_safe FROM model_call WHERE task_id=%s",
            (int(failed["task"]["task_id"]),),
        ).fetchone() == (source_outcome, False)
        expect(
            browser.post(
                f"{BASE}/tasks/{denied}/retry",
                headers=key(),
                json={**payload, "task_id": failed["task"]["task_id"]},
            ),
            409,
            "retry_unavailable",
        )

    cancelled = missing()
    with patch.object(
        gateway,
        "_request",
        side_effect=httpx.ConnectTimeout("synthetic pre-send connect timeout"),
    ):
        run(db, owner, gateway, store, cancelled, "model_unavailable")
    expect(
        browser.post(
            f"{BASE}/tasks/{cancelled}/retry",
            json=action(snapshot(browser, cancelled), "retry"),
            headers=key(),
        )
    )
    expect(
        browser.post(
            f"{BASE}/tasks/{cancelled}/cancel",
            json=action(snapshot(browser, cancelled), "cancel"),
            headers=key(),
        )
    )
    assert queue.scan(db, LOCAL["register_slot"](owner)) is None

    spent = missing()
    before = len(server.book)
    with patch.object(
        gateway, "_request", side_effect=httpx.ConnectTimeout("pre-send")
    ):
        for remaining in (3, 2, 1):
            run(db, owner, gateway, store, spent, "model_unavailable")
            failed = snapshot(browser, spent)
            assert failed["retry_remaining"] == remaining
            expect(
                browser.post(
                    f"{BASE}/tasks/{spent}/retry",
                    json=action(failed, "retry"),
                    headers=key(),
                )
            )
        run(db, owner, gateway, store, spent, "model_unavailable")
    exhausted = snapshot(browser, spent)
    assert exhausted["retry_remaining"] == 0 and not exhausted["allowed_actions"]
    assert len(exhausted["attempts"]) == 4 and len(server.book) == before

    revoked = missing()
    with patch.object(
        gateway,
        "_request",
        side_effect=httpx.ConnectTimeout("synthetic pre-send connect timeout"),
    ):
        run(db, owner, gateway, store, revoked, "model_unavailable")
    previous = action(snapshot(browser, revoked), "retry")
    owner.execute(
        "UPDATE resource_version SET revoked_at=clock_timestamp() WHERE (scope_id,resource_id,version)=(1,%s,%s)",
        (first.model_id, first.model_version),
    )
    blocked = snapshot(browser, revoked)
    assert (
        blocked["blocked"]["code"] == "release_revoked"
        and not blocked["allowed_actions"]
    )
    before = len(server.book)
    expect(
        browser.post(f"{BASE}/tasks/{revoked}/retry", json=previous, headers=key()),
        409,
        "release_revoked",
    )
    assert len(server.book) == before
    opened = expect(submit(browser, second, message="用新版本另开"))["root_id"]
    run(db, owner, gateway, store, opened, "done")
    assert len(server.book) == before + 1 and server.book[-1]["model"] == "second-model"
    assert snapshot(browser, revoked)["state"] == "failed"
    emit(
        "retry",
        attempts=rows,
        retry_preserved_resource_version=first.version,
        spent_steps=2,
        busy_instance_rejected=True,
        unknown_denied=True,
        rejection_denied=True,
        cancelled_retry_never_sent=True,
        retry_limit_enforced=True,
        revoked_never_sent=True,
        new_root_version=second.version,
    )


@contextmanager
def formal_space():
    with (
        DB["cluster"](),
        DB["db"]() as owner,
        peer() as server,
        patch.object(Handler, "reply", respond),
    ):
        assert "0043_instances_and_attempts.sql" in migrate(owner)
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
        runner_dsn = make_conninfo(dsn, user="aet_runner", password=password)
        env = {
            "DATABASE_URL": auth,
            "TASK_DATABASE_URL": tasks,
            "SETUP_KEY": "",
            "ALLOW_KEYLESS_SETUP": "1",
            "TASK_ADMISSION_OPEN": "1",
            "AET_FILES_ENDPOINT": os.environ["TEST_URL"],
            "AET_FILES_BUCKET": os.environ["TEST_P112_BUCKET"],
            "AET_FILES_ACCESS_KEY": os.environ["RUSTFS_ACCESS_KEY"],
            "AET_FILES_SECRET_KEY": os.environ["RUSTFS_SECRET_KEY"],
        }
        with (
            patch.dict(os.environ, env),
            API["client"]() as browser,
            psycopg.connect(runner_dsn, autocommit=True) as db,
        ):
            expect(
                browser.post(
                    f"{BASE}/auth/setup", json=API["credentials"]("instances")
                ),
                201,
            )
            owner.execute("INSERT INTO queue_policy VALUES(1,1,true,20,2,'sandbox')")
            LOCAL["register_slot"](owner)
            route = Connection(
                SCOPE,
                uuid4(),
                "local-vllm",
                "first-model",
                "live",
                server.base + "/chat/completions",
                uuid4(),
                True,
                False,
            )
            alternate = replace(
                route, ref=uuid4(), model="second-model", credential_version=uuid4()
            )
            broker = Broker(
                "live",
                [
                    (route, SecretStr(server.secret)),
                    (alternate, SecretStr(server.secret)),
                ],
                local_vllm_port=server.server_port,
            )
            guide_expert = publish(
                owner,
                SCOPE,
                broker,
                route,
                name="引导专家",
                native_tools=["calculate"],
                context_limit=8192,
            )
            first = publish(
                owner, SCOPE, broker, route, name="固定版本专家", context_limit=8192
            )
            second = publish(
                owner, SCOPE, broker, alternate, name="固定版本专家", context_limit=8192
            )
            assert (
                first.resource_id == second.resource_id
                and first.version == 1
                and second.version == 2
            )
            gateway = Gateway(broker, timeout=30)
            store = Store(DB["client"](), os.environ["TEST_P112_BUCKET"])
            yield (
                browser,
                owner,
                db,
                gateway,
                store,
                server,
                guide_expert,
                first,
                second,
            )


def main():
    assert __debug__
    with formal_space() as (
        browser,
        owner,
        db,
        gateway,
        store,
        server,
        guide_expert,
        first,
        second,
    ):
        followups(browser, owner, db, gateway, store, server, guide_expert)
        failures(browser, owner, db, gateway, store, server, first, second)
    emit("summary", status="PASS")


if __name__ == "__main__":
    main()
