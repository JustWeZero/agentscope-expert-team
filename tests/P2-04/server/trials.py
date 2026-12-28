"""Run draft trials through the real task ledger, runner and loopback provider."""

import json
import os
import runpy
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr
from starlette.routing import Mount

from app import api, runner
from app.api import trials
from app.catalog.presets import publish
from app.checkpoints import Store
from app.models.broker import Broker, Connection
from app.models.gateway import Gateway
from app.scheduler import queue
from app.storage import Scope, migrate, scoped
from deploy.runner import guest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tests/P1-20/protocol"))
from peer import Handler, peer

DB = runpy.run_path(str(ROOT / "tests/P1-12/lab.py"))
API = runpy.run_path(str(ROOT / "tests/P2-01/api/drafts.py"))
SCOPE = Scope(1, 1, 1, 1)
PATH = "/api/v1/trials"


def emit(case, **fields):
    print(json.dumps(dict(case=case, **fields)), flush=True)


def configure_routes():
    if any(getattr(route, "path", None) == f"{PATH}/plan" for route in api.app.routes):
        return
    mounts = [route for route in api.app.routes if isinstance(route, Mount)]
    for mount in mounts:
        api.app.routes.remove(mount)
    api.app.include_router(trials.routes(api.connect, api.require_session))
    api.app.routes.extend(mounts)


def request(browser, method, path, *, body=None, status=200, code=None, key=None):
    headers = {"Idempotency-Key": key} if key else {}
    response = browser.request(method, path, json=body, headers=headers)
    if status == 204:
        assert response.status_code == 204, response.text
        return None
    return API["expect"](response, status, code)


def model_response(self):
    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
    assert self.authorized()
    if self.path == "/tokenize":
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.send({"count": 512, "max_model_len": 8192}, document=True)
        return

    messages = body["messages"]
    names = [item["function"]["name"] for item in body.get("tools", [])]
    last = messages[-1]
    generation = uuid4().hex
    self.server.book.append(
        {
            "role": last["role"],
            "names": names,
            "roles": [line["role"] for line in messages],
            "mode": "live" if "remember" in names else "simulate",
        }
    )
    call = None
    if last["role"] != "tool":
        name, arguments = (
            (
                "remember",
                {"key": "trial-entry", "value": "captured once", "expected_version": 0},
            )
            if "remember" in names
            else ("calculate", {"expression": "2+3"})
        )
        assert name in names
        call = {
            "name": name,
            "arguments": json.dumps(arguments),
            "call_id": f"trial_{generation}",
        }
    self.send_response(200)
    self.send_header("X-Request-ID", generation)
    self.send_header("Content-Type", "text/event-stream")
    self.end_headers()
    self.chat(
        f"gen_{generation}",
        "试跑已执行。" if call is None else "正在处理。",
        call,
        body["stream"],
    )


def register_slot(owner):
    holder = uuid4()
    owner.execute(
        """INSERT INTO executor(holder,token_hash,v,capability,isolation,expires_at,pool_id,slot_id,agent_ready)
           VALUES(%s,sha256(%s),1,'direct','sandbox',clock_timestamp()+interval '5 minutes',
                  gen_random_uuid(),gen_random_uuid(),true)""",
        (holder, holder.bytes),
    )
    return holder


class LostAfterEffect(Exception):
    """Stop the driver after the authorized effect commits and before checkpoint publication."""


def execution(
    db,
    owner,
    gateway,
    store,
    root_id,
    *,
    interrupt=False,
    recovered=False,
    expected_epoch=None,
    outcome="done",
):
    holder = register_slot(owner)
    offer = queue.scan(db, holder)
    assert offer is not None and offer.message.root_id == root_id
    ticket = queue.claim(db, holder, offer, timedelta(seconds=8 if interrupt else 120))
    assert ticket and queue.apply(db, holder, ticket, "start")
    assert ticket.offer.lease_epoch == str(expected_epoch or (2 if recovered else 1))

    def lose_checkpoint(turn, *args, **kwargs):
        assert owner.execute(
            "SELECT receipt FROM agent_trial_effect WHERE (scope_id,task_id)=(%s,%s)",
            turn.key[:2],
        ).fetchone() == ({"version": 1},)
        raise LostAfterEffect

    class Slot:
        def __init__(self):
            self.holder = holder
            self.hello = {"interval": 10}
            self.proc = SimpleNamespace(poll=lambda: None)

        def claim(self):
            return ticket

        def call(self, action, **args):
            if action == "open":
                return 1, None
            if action in ("release", "detach"):
                return None
            if action == "renew":
                assert queue.apply(db, holder, ticket, "renew")
                return None
            args.pop("handle")
            return executor.submit(dispatch, {"op": action, **args}).result()

    def serve(report, delegate):
        nonlocal dispatch
        dispatch = delegate
        assert report["agentscope"] == "2.0.13"
        result = runner.run_once(Slot(), db, gateway, store)
        assert result["outcome"] == outcome, result

    dispatch = None
    with (
        ThreadPoolExecutor(1) as executor,
        patch.object(guest, "usage", dict),
        patch.object(guest, "serve", serve),
        patch.dict(os.environ, OPENBLAS_NUM_THREADS="1"),
        patch("app.runner.tools._publish", lose_checkpoint)
        if interrupt
        else nullcontext(),
    ):
        try:
            guest.agent_session({})
        except LostAfterEffect:
            assert interrupt
        else:
            assert not interrupt
    return ticket


def regain_execution(owner, ticket):
    deadline = monotonic() + 12
    while owner.execute(
        "SELECT due>clock_timestamp() FROM task WHERE scope_id=1 AND task_id=%s",
        (int(ticket.offer.message.task_id),),
    ).fetchone()[0]:
        assert monotonic() < deadline, "trial lease did not finish"
        sleep(0.05)


def flow(browser, other, owner, db, gateway, store, peer_server, draft):
    def plan(mode="simulate", message="验证试跑权限", identity=None):
        return request(
            browser,
            "POST",
            f"{PATH}/plan",
            status=201,
            body={
                "agent_id": draft,
                "revision": 1,
                "mode": mode,
                "message": message,
                "trial_id": identity,
            },
        )

    def start(prepared, message="验证试跑权限", key=None):
        return request(
            browser,
            "POST",
            PATH,
            status=201,
            key=key or uuid4().hex,
            body={"plan_id": prepared["plan_id"], "message": message},
        )

    sim = plan()
    live = plan("live")
    assert (
        sim["permissions"]["writable_objects"] == []
        and live["permissions"]["writable_objects"]
    )
    assert (
        sim["permissions"]["external_targets"] and "message" in sim["external_fields"]
    )
    assert not peer_server.book
    request(
        other,
        "POST",
        PATH,
        status=404,
        code="not_found",
        key=uuid4().hex,
        body={"plan_id": sim["plan_id"], "message": "验证试跑权限"},
    )
    idempotency = uuid4().hex
    first = start(sim, key=idempotency)
    live_run = start(live)
    p = f"{PATH}/{first['id']}"
    q = f"{PATH}/{live_run['id']}"

    with patch.dict(os.environ, TASK_ADMISSION_OPEN="0"):
        assert start(sim, key=idempotency) == first
        request(
            browser,
            "POST",
            PATH,
            key=uuid4().hex,
            status=409,
            code="admission_closed",
            body={"plan_id": sim["plan_id"], "message": "验证试跑权限"},
        )
    request(browser, "POST", f"{p}/clear", body={}, status=204)
    assert {item["id"] for item in request(browser, "GET", PATH)["items"]} == {
        live_run["id"]
    }
    assert len(request(browser, "GET", PATH + "?include_hidden=true")["items"]) == 2
    assert request(browser, "GET", p)["trial"]["status"] == "active"
    request(other, "GET", p, status=404, code="not_found")
    for result in (first, live_run):
        request(
            browser,
            "GET",
            f"/api/v1/tasks/{result['root_id']}",
            status=404,
            code="not_found",
        )
        request(
            browser,
            "GET",
            f"/api/v1/conversations/{result['conversation_id']}",
            status=404,
            code="not_found",
        )
        request(
            browser,
            "DELETE",
            f"/api/v1/conversations/{result['conversation_id']}",
            body={},
            status=404,
            code="not_found",
        )
    assert not request(browser, "GET", "/api/v1/conversations")["recent"]
    assert (
        request(browser, "GET", f"{p}/events")["events"][0]["kind"] == "task.submitted"
    )

    execution(db, owner, gateway, store, first["root_id"])
    assert request(browser, "GET", p)["snapshot"]["answer"] == "试跑已执行。"
    assert not owner.execute("SELECT 1 FROM agent_trial_effect").fetchone()
    assert request(browser, "GET", q)["trial"]["status"] == "active"
    interrupted = execution(
        db, owner, gateway, store, live_run["root_id"], interrupt=True
    )
    assert len(peer_server.book) == 3
    assert owner.execute("SELECT version FROM agent_trial_memory").fetchone() == (1,)
    regain_execution(owner, interrupted)
    execution(db, owner, gateway, store, live_run["root_id"], recovered=True)
    assert not queue.apply(db, interrupted.holder, interrupted, "renew")
    assert request(browser, "GET", q)["snapshot"]["answer"] == "试跑已执行。"
    assert owner.execute("SELECT count(*) FROM agent_trial_effect").fetchone() == (1,)
    assert owner.execute("SELECT count(*) FROM agent_trial_memory").fetchone() == (1,)
    assert owner.execute("SELECT count(*) FROM native_memory").fetchone() == (0,)
    assert owner.execute("SELECT count(*) FROM formal_model_usage").fetchone() == (0,)
    assert owner.execute("SELECT count(*) FROM trial_model_usage").fetchone() == (4,)
    assert len(peer_server.book) == 4
    assert all(
        entry["names"] == ["calculate"]
        for entry in peer_server.book
        if entry["mode"] == "simulate"
    )
    assert all(entry["roles"][0] == "system" for entry in peer_server.book)

    unconsumed = plan("live")
    request(
        browser,
        "POST",
        PATH,
        key=uuid4().hex,
        status=409,
        code="permissions_changed",
        body={"plan_id": unconsumed["plan_id"], "message": "换一条输入"},
    )
    expired_id = owner.execute(
        """INSERT INTO agent_trial_plan(scope_id,agent_id,draft_revision,mode,input_hash,approval_hash,expires_at)
           SELECT scope_id,agent_id,draft_revision,mode,input_hash,approval_hash,clock_timestamp()-interval '1 second'
           FROM agent_trial_plan WHERE plan_id=%s RETURNING plan_id""",
        (UUID(unconsumed["plan_id"]),),
    ).fetchone()[0]
    request(
        browser,
        "POST",
        PATH,
        key=uuid4().hex,
        status=409,
        code="plan_expired",
        body={"plan_id": str(expired_id), "message": "验证试跑权限"},
    )

    continued_plan = plan(identity=first["id"])
    continued = request(
        browser,
        "POST",
        f"{p}/continue",
        status=201,
        key=uuid4().hex,
        body={"plan_id": continued_plan["plan_id"], "message": "验证试跑权限"},
    )
    snapshot = request(browser, "GET", p)["snapshot"]
    assert (
        continued["conversation_id"] == first["conversation_id"]
        and continued["root_id"] != first["root_id"]
    )
    cancel = next(
        action
        for action in snapshot["allowed_actions"]
        if action["command"] == "cancel"
    )
    request(
        browser,
        "POST",
        f"{p}/stop",
        key=uuid4().hex,
        body={**cancel, "root_id": continued["root_id"]},
    )
    assert request(browser, "GET", p)["trial"]["status"] == "cancelled"
    assert request(browser, "GET", q)["trial"]["status"] == "done"

    expiring_id, expiry = owner.execute(
        """INSERT INTO agent_trial_plan(scope_id,agent_id,draft_revision,mode,input_hash,approval_hash,expires_at)
           SELECT scope_id,agent_id,draft_revision,mode,input_hash,approval_hash,clock_timestamp()+interval '8 seconds'
           FROM agent_trial_plan WHERE plan_id=%s RETURNING plan_id,expires_at""",
        (UUID(unconsumed["plan_id"]),),
    ).fetchone()
    late = start({"plan_id": str(expiring_id)})
    deadline = monotonic() + 12
    while owner.execute("SELECT clock_timestamp()<%s", (expiry,)).fetchone()[0]:
        assert monotonic() < deadline, "trial approval did not expire"
        sleep(0.05)
    execution(db, owner, gateway, store, late["root_id"], outcome="tool_denied")
    assert owner.execute("SELECT count(*) FROM agent_trial_effect").fetchone() == (1,)
    assert len(peer_server.book) == 5
    assert owner.execute("SELECT count(*) FROM trial_model_usage").fetchone() == (5,)
    assert owner.execute("SELECT count(*) FROM formal_model_usage").fetchone() == (0,)

    current = browser.get(f"/api/v1/agents/{draft}/draft")
    assert owner.execute(
        "SELECT state FROM root_task WHERE root_id=%s", (int(late["root_id"]),)
    ).fetchone() == ("failed",)
    released = browser.post(
        f"/api/v1/agents/{draft}/releases",
        headers={"If-Match": current.headers["ETag"]},
        json={"name": "试跑失败后发布"},
    )
    assert released.status_code == 200, released.text
    assert released.json()["revision"] == 2
    emit("publish_after_failure", version=1, draft_revision=2)
    updated = browser.put(
        f"/api/v1/agents/{draft}/draft",
        headers={"If-Match": released.headers["ETag"]},
        json={**current.json()["content"], "instructions": "新稿。"},
    )
    assert updated.status_code == 200, updated.text
    request(
        browser,
        "POST",
        f"{PATH}/plan",
        status=409,
        code="trial_stale",
        body={
            "agent_id": draft,
            "revision": 1,
            "mode": "simulate",
            "message": "另开",
            "trial_id": first["id"],
        },
    )
    fresh = request(
        browser,
        "POST",
        f"{PATH}/plan",
        status=201,
        body={"agent_id": draft, "revision": 3, "mode": "live", "message": "改稿后"},
    )
    model_ref = updated.json()["content"]["model"]
    owner.execute(
        "UPDATE resource_version SET revoked_at=clock_timestamp() WHERE (scope_id,resource_id,version)=(1,%s,%s)",
        (int(model_ref["id"]), model_ref["version"]),
    )
    request(
        browser,
        "POST",
        PATH,
        key=uuid4().hex,
        status=409,
        code="dependency_unavailable",
        body={"plan_id": fresh["plan_id"], "message": "改稿后"},
    )
    assert owner.execute("SELECT count(*) FROM agent_trial_effect").fetchone() == (1,)
    assert len(peer_server.book) == 5
    emit(
        "trials",
        simulation_internal_writes=0,
        live_internal_writes=1,
        persisted_receipts=1,
        recovered_effect_without_repeat=True,
        model_requests=5,
        formal_requests=0,
        clear_kept_running=True,
        cancel_selected_only=True,
        replay_when_closed=True,
        wrong_owner_denied=True,
        stale_draft_denied=True,
        altered_input_denied=True,
        expired_plan_denied=True,
        expired_effect_denied=True,
        revoked_model_denied=True,
    )


def main():
    assert __debug__
    configure_routes()
    with (
        DB["cluster"](),
        DB["db"]() as owner,
        peer() as model,
        patch.object(Handler, "reply", model_response),
    ):
        applied = migrate.migrate(owner)
        assert "0040_trial_execution.sql" in applied and not migrate.migrate(owner)
        dsn = make_conninfo(
            host="127.0.0.1",
            port=os.environ["TEST_PG"],
            dbname="postgres",
            user="postgres",
            password=os.environ["POSTGRES_PASSWORD"],
        )
        identity = API["login_role"](owner, dsn, "identity")
        tasks = API["login_role"](owner, dsn, "tasks")
        owner.execute("CREATE ROLE aet_scheduler")
        password = uuid4().hex
        from psycopg import sql

        owner.execute(
            sql.SQL("CREATE ROLE aet_runner LOGIN PASSWORD {}").format(
                sql.Literal(password)
            )
        )
        for grant in ("scheduler", "checkpoint", "model", "runner"):
            owner.execute((ROOT / f"db/{grant}_grants.sql").read_text(encoding="utf8"))
        execution_dsn = make_conninfo(dsn, user="aet_runner", password=password)
        env = {
            "DATABASE_URL": identity,
            "TASK_DATABASE_URL": tasks,
            "ALLOW_KEYLESS_SETUP": "1",
            "SETUP_KEY": "",
            "TASK_ADMISSION_OPEN": "1",
        }
        with (
            patch.dict(os.environ, env),
            API["client"]() as browser,
            API["client"]() as other,
            psycopg.connect(execution_dsn, autocommit=True) as db,
        ):
            API["expect"](
                browser.post(
                    "/api/v1/auth/setup", json=API["credentials"]("trial-owner")
                ),
                201,
            )
            API["expect"](
                other.post(
                    "/api/v1/auth/register", json=API["credentials"]("trial-member")
                ),
                201,
            )
            owner.execute("INSERT INTO queue_policy VALUES(1,1,true,20,1,'sandbox')")
            register_slot(owner)
            route = Connection(
                SCOPE,
                uuid4(),
                "local-vllm",
                model.model,
                "live",
                model.base + "/chat/completions",
                uuid4(),
                True,
                False,
            )
            broker = Broker(
                "live",
                [(route, SecretStr(model.secret))],
                local_vllm_port=model.server_port,
            )
            expert = publish(owner, SCOPE, broker, route, context_limit=8192)
            draft = API["create"](
                browser,
                {
                    "kind": "native",
                    "name": "试跑专家",
                    "instructions": "执行获准工具。",
                    "model": {
                        "origin": "preset",
                        "id": str(expert.model_id),
                        "version": expert.model_version,
                    },
                    "tools": [{"name": "calculate"}, {"name": "remember"}],
                },
            )
            store = Store(DB["client"](), os.environ["TEST_P112_BUCKET"])
            flow(
                browser,
                other,
                owner,
                db,
                Gateway(broker, timeout=30),
                store,
                model,
                draft,
            )
            with (
                psycopg.connect(tasks, autocommit=True) as formal,
                scoped(formal, SCOPE),
            ):
                assert formal.execute("SELECT count(*) FROM event").fetchone() == (0,)
                assert formal.execute("SELECT count(*) FROM turn_stats").fetchone() == (
                    0,
                )
    emit("summary", status="PASS")


if __name__ == "__main__":
    main()
