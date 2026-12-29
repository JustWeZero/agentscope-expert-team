"""Verify database clocks, quota gates and a durable wait through actual Sandbox restarts."""

import json
import os
import runpy
import sys
from datetime import timedelta
from pathlib import Path
from statistics import median
from time import monotonic, perf_counter, sleep
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "P2-06" / "server"))
from controls import BASE, SCOPE, action, expect, key, snapshot, submit
from lifecycle import LOCAL, Handler, emit, formal_space, run

from app import runner
from app.catalog.presets import publish
from app.identity import Rejected
from app.sandbox.runtime import Runtime
from app.scheduler import queue
from app.storage import scoped
from app.tasks.commands import _emit
from app.team import budget, permissions
from contracts.agents import ResourceRef, TeamBudget, TeamStep


def lease(owner, db, root):
    holder = LOCAL["register_slot"](owner)
    offer = queue.scan(db, holder)
    assert offer and offer.message.root_id == root
    ticket = queue.claim(db, holder, offer, timedelta(seconds=90))
    assert ticket and queue.apply(db, holder, ticket, "start")
    return ticket


def sandbox_run(owner, db, gateway, store, root, outcome, *, claimed=None, external=False):
    runtime = Runtime(
        uuid4(),
        uuid4(),
        context=os.environ.get("AET_TEST_DOCKER_CONTEXT", "desktop-linux"),
        arch="amd64",
        agent_image=os.environ["AET_TEST_RUNNER_IMAGE"],
    )
    runtime.preflight()
    cids = []
    box = None

    class Slot:
        def __init__(self):
            self.holder = None
            self.ticket = None
            self.hello = {"interval": 2}
            self.proc = SimpleNamespace(poll=lambda: 0)

        def claim(self):
            self.ticket = claimed or lease(owner, db, root)
            assert self.ticket.offer.message.root_id == root
            self.holder = self.ticket.holder
            return self.ticket

        def call(self, op, **args):
            nonlocal box
            if op == "open":
                grant = queue.check(db, self.holder, self.ticket)
                assert grant is not None
                box = runtime.launch(
                    self.holder,
                    int(self.ticket.offer.lease_epoch),
                    uuid4(),
                    grant.instance_id,
                )
                assert (
                    box.ready["interfaces"] == ["lo"]
                    and box.ready["agentscope"] == "2.0.13"
                )
                cids.append(box.cid)
                return "budget", box.ready
            if op == "release":
                box.close()
                box = None
                return
            if op == "renew":
                assert queue.apply(db, self.holder, self.ticket, "renew")
                assert box.exchange({"op": "ping", "ttl": 5}) == {"ok": True}
                return
            assert args.pop("handle") == "budget"
            assert box.exchange({"op": "ping", "ttl": 5}) == {"ok": True}
            return box.exchange({"op": op, **args})

    slot = Slot()
    try:
        measured = runner.run_once(slot, db, gateway, store)
        assert measured["outcome"] == outcome, measured
        assert bool(cids) is not external and not runtime._ids(None)
    finally:
        if box:
            box.close()
    return slot.ticket


def asks(self, generation, text, call, stream):
    if self.server.book[-1]["model"] == "first-model":
        incoming = self.server.book[-1]["messages"]
        if not any(message["role"] == "tool" for message in incoming):
            call = {
                "name": "ask_user",
                "call_id": "ask_" + uuid4().hex,
                "arguments": '{"question":"请确认地区"}',
            }
            text = "等待地区"
    return ORIGINAL_CHAT(self, generation, text, call, stream)


ORIGINAL_CHAT = Handler.chat


def freeze(owner, root, **values):
    with scoped(owner, SCOPE):
        budget.freeze(owner, 1, int(root), TeamBudget(**values))


def count(db, phase, root):
    return db.execute(
        "SELECT count(*) FROM team_interval WHERE (scope_id,root_id,phase)=(1,%s,%s)",
        (int(root), phase),
    ).fetchone()[0]


def stopped_usage(owner, task):
    used, elapsed = owner.execute(
        """SELECT used, stopped_at-started_at FROM execution_budget
           WHERE (scope_id,task_id)=(1,%s)""",
        (int(task),),
    ).fetchone()
    assert elapsed is not None
    return used, elapsed


def age_wait(owner, root):
    # Model the elapsed wall time in the isolated database without shortening a real lease.
    with owner.transaction():
        owner.execute("ALTER TABLE question DISABLE TRIGGER fixed")
        owner.execute(
            "UPDATE question SET created_at=created_at-interval '25 hours' WHERE root_id=%s",
            (int(root),),
        )
        owner.execute("ALTER TABLE question ENABLE TRIGGER fixed")
        owner.execute(
            "UPDATE team_interval SET began_at=began_at-interval '25 hours' WHERE root_id=%s AND phase='user'",
            (int(root),),
        )
        owner.execute(
            """UPDATE execution_budget b SET started_at=started_at-interval '25 hours',
                   stopped_at=stopped_at-interval '25 hours'
               FROM task t WHERE (b.scope_id,b.task_id)=(t.scope_id,t.task_id)
                 AND (t.scope_id,t.root_id,t.state)=(1,%s,'waiting') AND b.stopped_at IS NOT NULL""",
            (int(root),),
        )


def reply_to(question, answer="华北"):
    fields = (
        "root_id",
        "task_id",
        "attempt_no",
        "revision_no",
        "question_id",
        "wait_version",
    )
    return {
        "command": "reply",
        "answer": answer,
        **{field: question[field] for field in fields},
    }


def waiting(browser, owner, db, gateway, store, server, alternate):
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
        name="预算待答专家",
        native_tools=["ask_user"],
        context_limit=8192,
    )
    root = expect(submit(browser, expert, message="先问地区"))["root_id"]
    freeze(owner, root)

    def slow_response(*args):
        before = snapshot(browser, root)["team_budget"]["elapsed"]["active_ms"]
        sleep(0.35)
        after = snapshot(browser, root)["team_budget"]["elapsed"]["active_ms"]
        assert after - before >= 300
        emit("sync_network", active_delta_ms=after - before)
        return asks(*args)

    with patch.object(Handler, "chat", slow_response):
        first = sandbox_run(owner, db, gateway, store, root, "waiting")
    began = owner.execute("SELECT clock_timestamp()").fetchone()[0]
    snap = snapshot(browser, root)
    assert snap["state"] == "waiting" and len(snap["questions"]) == 1
    elapsed = snap["team_budget"]["elapsed"]
    assert elapsed["active_ms"] > 0 and elapsed["external_ms"] == 0
    assert snap["team_budget"]["limits"] == {
        "parallel": 4,
        "depth": 1,
        "per_expert": 8,
        "retries": 3,
        "queue_seconds": 900,
    }
    assert (
        owner.execute(
            "SELECT 1 FROM active_leases WHERE holder=%s", (str(first.holder),)
        ).fetchone()
        is None
    )
    assert queue.check(db, first.holder, first) is None
    assert count(owner, "user", root) == 1
    task = first.offer.message.task_id
    used, charged = stopped_usage(owner, task)

    other = expect(submit(browser, alternate, message="执行等待期间的另一个目标"))[
        "root_id"
    ]
    run(db, owner, gateway, store, other, "done")
    assert (
        snapshot(browser, root)["team_budget"]["elapsed"]["active_ms"]
        == elapsed["active_ms"]
    )

    age_wait(owner, root)
    with psycopg.connect(
        db.info.dsn, password=db.info.password, autocommit=True
    ) as restarted:
        aged = snapshot(browser, root)
        assert (
            aged["state"] == "waiting"
            and aged["team_budget"]["elapsed"]["user_ms"] > 24 * 3600 * 1000
        )
        assert aged["team_budget"]["elapsed"]["active_ms"] == elapsed["active_ms"]
        assert "active_remaining_ms" not in aged["team_budget"]
        assert "attempt_remaining_ms" not in aged["team_budget"]["attempts"][0]
        assert aged["team_budget"]["attempts"][0]["retries_remaining"] == 3
        question = aged["questions"][0]
        body = reply_to(question)
        token = key()
        reply = expect(
            browser.post(f"{BASE}/tasks/{root}/replies", json=body, headers=token)
        )
        assert (
            expect(
                browser.post(f"{BASE}/tasks/{root}/replies", json=body, headers=token)
            )
            == reply
        )
        assert stopped_usage(owner, task) == (used, charged)
        with patch.object(Handler, "chat", asks):
            second = sandbox_run(owner, restarted, gateway, store, root, "done")
    done = snapshot(browser, root)
    assert done["state"] == "done" and not done["questions"]
    final_steps, final_charge = stopped_usage(owner, task)
    assert (used, final_steps) == (
        1,
        3,
    )  # Resume charges the tool result and the final model turn.
    assert charged < final_charge < timedelta(minutes=15)
    assert done["team_budget"]["elapsed"]["active_ms"] > elapsed["active_ms"]
    assert done["team_budget"]["attempts"][0]["retries_remaining"] == 3
    assert second.offer.message.attempt_no == first.offer.message.attempt_no == 1
    assert second.offer.lease_epoch == "2" and second.holder != first.holder
    assert count(owner, "active", root) == 2 and count(owner, "user", root) == 1
    assert "华北" in json.dumps(server.book[-1], ensure_ascii=False)
    ended = owner.execute("SELECT clock_timestamp()").fetchone()[0]
    emit(
        "durable_wait",
        started_at=began.isoformat(),
        ended_at=ended.isoformat(),
        real_wall_seconds=(ended - began).total_seconds(),
        simulated_wait_ms=done["team_budget"]["elapsed"]["user_ms"],
        steps_before=used,
        steps_after=final_steps,
        runner_active_ms_before=round(charged.total_seconds() * 1000),
        runner_active_ms_after=round(final_charge.total_seconds() * 1000),
        active_ms_before=elapsed["active_ms"],
        active_ms_after=done["team_budget"]["elapsed"]["active_ms"],
        active_ms_during_wait=aged["team_budget"]["elapsed"]["active_ms"],
        waiting_slots=0,
        sandbox_released=True,
        other_goal_finished=True,
        attempt=1,
        lease_epoch=2,
    )
    return expert


def expiry(browser, owner, db, expert):
    root = expect(submit(browser, expert, message="排队到期测试"))["root_id"]
    freeze(owner, root, queue_seconds=1)
    deadline = monotonic() + 4
    while True:
        remaining = snapshot(browser, root)["team_budget"]["elapsed"]["queue_ms"]
        if remaining >= 1000:
            break
        assert monotonic() < deadline
        sleep(0.05)
    assert queue.expire_budgets(db) == 1
    view = snapshot(browser, root)
    assert view["state"] == "failed" and view["blocked"]["code"] == "budget_exhausted"
    assert view["team_budget"]["stops"][0]["reason"] == "queue"
    assert view["team_budget"]["elapsed"]["active_ms"] == 0
    emit("queue_expired", phase="queue", active_ms=0)


def long_execution(browser, owner, db, expert):
    root = expect(submit(browser, expert, message="长时间执行仍可续租"))["root_id"]
    freeze(owner, root, attempt_seconds=1, active_seconds=1)
    ticket = lease(owner, db, root)
    owner.execute(
        """UPDATE team_interval SET began_at=began_at-interval '2 hours'
        WHERE root_id=%s AND phase='active' AND ended_at IS NULL""",
        (int(root),),
    )
    assert queue.apply(db, ticket.holder, ticket, "renew")
    view = snapshot(browser, root)["team_budget"]
    assert view["elapsed"]["active_ms"] >= 7200000 and not view["stops"]
    stop_tree(browser, root)
    emit("active_unlimited", elapsed=view["elapsed"]["active_ms"], renewed=True)


def scoped_child(owner, root, parent, expert):
    row = owner.execute(
        "SELECT revision_no,stop_epoch FROM root_task WHERE (scope_id,root_id)=(1,%s)",
        (root,),
    ).fetchone()
    task = owner.execute(
        """INSERT INTO task(scope_id,root_id,revision_no,stop_epoch,resource_id,version)
        VALUES(1,%s,%s,%s,%s,%s) RETURNING task_id""",
        (root, *row, expert.resource_id, expert.version),
    ).fetchone()[0]
    owner.execute(
        "INSERT INTO attempt(scope_id,task_id,attempt_no) VALUES(1,%s,1)", (task,)
    )
    owner.execute(
        "INSERT INTO task_edge(scope_id,root_id,revision_no,source_id,target_id,kind) VALUES(1,%s,%s,%s,%s,'delegate')",
        (root, row[0], parent, task),
    )
    _emit(owner, 1, task, 1, "task.submitted", "dispatch", f"v1:{row[0]}:{row[1]}")
    return task


def stop_tree(browser, root):
    state = snapshot(browser, root)
    payload = {k: v for k, v in action(state, "cancel").items() if k != "command"}
    expect(
        browser.post(
            f"{BASE}/tasks/{root}/graph/stop",
            json=payload | {"scope": "all"},
            headers=key(),
        )
    )


def delegated_wait(browser, owner, db, gateway, store, asker, sibling):
    created = expect(submit(browser, sibling, message="主管保留工作权"))
    root = created["root_id"]
    freeze(owner, root, parallel=2)
    parent = int(snapshot(browser, root)["task"]["task_id"])
    children = []
    with scoped(owner, SCOPE):
        for index, expert in enumerate((asker, sibling)):
            task = scoped_child(owner, int(root), parent, expert)
            children.append(task)
            instance = owner.execute(
                """INSERT INTO chat_instance(scope_id,conversation_id,resource_id,version)
                VALUES(1,%s,%s,%s) RETURNING instance_id""",
                (int(created["conversation_id"]), expert.resource_id, expert.version),
            ).fetchone()[0]
            owner.execute(
                "INSERT INTO task_instance VALUES (1,%s,%s)", (task, instance)
            )
            ref = ResourceRef(
                origin="preset", id=str(expert.resource_id), version=expert.version
            )
            permissions.freeze(
                owner,
                1,
                task,
                TeamStep(
                    key=f"budget_{index}",
                    candidate=ref,
                    allowed_tools=["ask_user"] if index == 0 else [],
                ),
                instruction=f"委派事项 {index}",
            )
    assert int(lease(owner, db, root).offer.message.task_id) == parent
    with patch.object(Handler, "chat", asks):
        asked = sandbox_run(owner, db, gateway, store, root, "waiting")
    assert int(asked.offer.message.task_id) == children[0]
    current = snapshot(browser, root)
    (question,) = [
        q
        for q in expect(browser.get(f"{BASE}/questions"))["questions"]
        if q["root_id"] == root
    ]
    assert int(question["task_id"]) == children[0] and current["state"] == "active"
    done = sandbox_run(owner, db, gateway, store, root, "done")
    assert int(done.offer.message.task_id) == children[1]
    assert snapshot(browser, root)["state"] == "active"
    stop_tree(browser, root)
    expect(
        browser.post(
            f"{BASE}/tasks/{root}/replies",
            headers=key(),
            json=reply_to(question, "过期补答"),
        ),
        409,
        "stale_action",
    )
    emit(
        "delegated_wait",
        root_stayed_active=True,
        sibling_completed=True,
        cancelled_wait_rejected=True,
    )


def quotas(browser, owner, db, expert):
    root = expect(submit(browser, expert, message="并发和决策额度"))["root_id"]
    # Make workspace capacity larger than the goal cap so it cannot mask the gate.
    owner.execute("UPDATE queue_policy SET run_limit=6 WHERE org_id=1 AND workspace_id=1")
    freeze(owner, root, parallel=1, depth=1, per_expert=1)
    task = int(snapshot(browser, root)["task"]["task_id"])
    resource = expert.resource_id
    with scoped(db, SCOPE):
        budget.validate_delegations(
            db, 1, int(root), 1, [(task, resource, expert.version)]
        )
    with scoped(owner, SCOPE):
        child = scoped_child(owner, int(root), task, expert)
    with scoped(db, SCOPE):
        for parent, code in (
            (child, "delegation_depth"),
            (task, "expert_quota"),
            (999999, "invalid_parent"),
        ):
            try:
                budget.validate_delegations(
                    db, 1, int(root), 1, [(parent, resource, expert.version)]
                )
            except Rejected as denied:
                assert denied.code == code
            else:
                raise AssertionError(code)
        for no, meaningful in enumerate((False, False, True, False, False, False), 1):
            assert budget.record_decision(
                db, 1, int(root), 1, no, meaningful=meaningful
            )["exhausted"] == (no == 6)
        assert (
            budget.record_decision(db, 1, int(root), 1, 6, meaningful=False)[
                "consecutive_empty"
            ]
            == 3
        )
        try:
            budget.record_decision(db, 1, int(root), 1, 7, meaningful=True)
        except Rejected as denied:
            assert denied.code == "decision_exhausted"
        else:
            raise AssertionError("empty decisions did not exhaust the goal")
    with scoped(owner, SCOPE):
        for _ in range(3):
            scoped_child(owner, int(root), task, expert)
    tickets = [lease(owner, db, root) for _ in range(4)]
    assert queue.scan(db, LOCAL["register_slot"](owner)) is None
    assert snapshot(browser, root)["team_budget"]["limits"]["parallel"] == 4
    with scoped(owner, SCOPE):
        owner.execute(
            "UPDATE task SET state='waiting',holder=NULL,claimed_at=NULL,due=NULL WHERE (scope_id,task_id)=(1,%s)",
            (int(tickets[0].offer.message.task_id),),
        )
    assert lease(owner, db, root).offer.message.task_id not in {t.offer.message.task_id for t in tickets}
    emit("parallel_limit", running=4, queued=1, admitted_after_release=True)
    stop_tree(browser, root)

    parallel = expect(submit(browser, expert, message="并行区间并集"))["root_id"]
    freeze(owner, parallel, parallel=2)
    task = int(snapshot(browser, parallel)["task"]["task_id"])
    with scoped(owner, SCOPE):
        scoped_child(owner, int(parallel), task, expert)
    lease(owner, db, parallel)
    secondary = lease(owner, db, parallel)
    sleep(0.4)
    account = snapshot(browser, parallel)["team_budget"]
    union = account["elapsed"]["active_ms"]
    amounts = [t["active_ms"] for t in account["attempts"]]
    assert len(amounts) == 2 and max(amounts) <= union < sum(amounts) - 200, (
        union,
        amounts,
    )
    with scoped(owner, SCOPE):
        owner.execute(
            "UPDATE task SET state='waiting',holder=NULL,claimed_at=NULL,due=NULL WHERE (scope_id,task_id)=(1,%s)",
            (int(secondary.offer.message.task_id),),
        )
    paused = snapshot(browser, parallel)["team_budget"]["attempts"]
    deadline = monotonic() + 5
    while True:
        after = snapshot(browser, parallel)["team_budget"]
        if after["elapsed"]["external_ms"] > 0:
            break
        assert monotonic() < deadline, after
        sleep(0.05)
    task = secondary.offer.message.task_id

    def active_time(attempts):
        return next(x["active_ms"] for x in attempts if x["task_id"] == task)

    assert active_time(paused) == active_time(after["attempts"])
    external = after["elapsed"]
    assert external["external_ms"] > 0 and external["user_ms"] == 0
    stop_tree(browser, parallel)
    emit(
        "quotas",
        parallel_blocked=True,
        depth_blocked=True,
        expert_blocked=True,
        empty_decisions=3,
        active_union_ms=union,
        attempt_sum_ms=sum(amounts),
        external_wait_ms=external["external_ms"],
    )


def retry_wait(browser, owner, db, gateway, store, server, expert):
    root = expect(submit(browser, expert, message="安全重试额度"))["root_id"]
    freeze(owner, root, retries=1)
    before = len(server.book)
    with patch.object(
        gateway, "_request", side_effect=httpx.ConnectTimeout("pre-send fixture")
    ):
        run(db, owner, gateway, store, root, "model_unavailable")
    failed = snapshot(browser, root)
    assert failed["retry_remaining"] == 1
    expect(
        browser.post(
            f"{BASE}/tasks/{root}/retry", json=action(failed, "retry"), headers=key()
        )
    )
    queued = snapshot(browser, root)
    assert queued["task"]["attempt_no"] == 2 and queued["retry_remaining"] == 0
    assert (
        queued["team_budget"]["elapsed"]["active_ms"]
        == failed["team_budget"]["elapsed"]["active_ms"]
    )
    assert queued["team_budget"]["elapsed"]["active_ms"] > 0
    expect(
        browser.post(
            f"{BASE}/tasks/{root}/cancel", json=action(queued, "cancel"), headers=key()
        )
    )
    assert (
        queue.scan(db, LOCAL["register_slot"](owner)) is None
        and len(server.book) == before
    )
    emit("retry_wait_cancelled", original_and_retry_posts=0, retries_remaining=0)


def dispatch_timing(browser, owner, db, expert):
    baseline = os.getenv("AET_TEST_MAIN_QUEUE")
    schedulers = {}
    if baseline:
        schedulers["main"] = SimpleNamespace(**runpy.run_path(baseline))
    schedulers.update(unbudgeted=queue, budgeted=queue)
    samples = {kind: [] for kind in schedulers}
    for _ in range(5):
        for kind, scheduler in schedulers.items():
            root = expect(submit(browser, expert, message="调度对照"))["root_id"]
            if kind == "budgeted":
                freeze(owner, root)
            holder = LOCAL["register_slot"](owner)
            start = perf_counter()
            offer = scheduler.scan(db, holder)
            assert offer and offer.message.root_id == root
            assert scheduler.claim(db, holder, offer, timedelta(seconds=90))
            samples[kind].append((perf_counter() - start) * 1000)
            assert owner.execute(
                "SELECT count(*) FROM active_leases WHERE holder=%s", (str(holder),)
            ).fetchone() == (1,)
            expect(
                browser.post(
                    f"{BASE}/tasks/{root}/cancel",
                    headers=key(),
                    json=action(snapshot(browser, root), "cancel"),
                )
            )
    emit(
        "dispatch_timing",
        samples_ms={
            kind: [round(v, 2) for v in items] for kind, items in samples.items()
        },
        median_ms={kind: round(median(items), 2) for kind, items in samples.items()},
    )


def main():
    with formal_space() as (
        browser,
        owner,
        db,
        gateway,
        store,
        server,
        _,
        first,
        second,
    ):
        expiry(browser, owner, db, first)
        long_execution(browser, owner, db, first)
        quotas(browser, owner, db, first)
        retry_wait(browser, owner, db, gateway, store, server, first)
        asker = waiting(browser, owner, db, gateway, store, server, second)
        delegated_wait(browser, owner, db, gateway, store, asker, second)
        dispatch_timing(browser, owner, db, first)
    emit("summary", status="PASS")


if __name__ == "__main__":
    main()
