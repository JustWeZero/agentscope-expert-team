"""X10. Real HTTP, isolated PostgreSQL and independent scheduler and probe workers."""

import os
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parents[4]
P09 = ROOT / "tests/P1-09"
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-18")]

from cross_revocation import check, credentials, environment, lab, record

# P1-07 and P1-08 use the same local module names for different API clients.
sys.modules.pop("checks")
sys.modules.pop("run")
sys.path[:0] = [str(P09), str(ROOT / "tests/P1-08")]

import gate
import scenarios
from actors import Actor
from checks import counts

LIVE = runpy.run_path(str(P09 / "run.py"))
BODY = {
    "command": "submit",
    "resource_id": "1",
    "version": 1,
    "message": "X10 lifecycle probe",
}


class ObservedActor(Actor):
    def __init__(self, url, key):
        super().__init__(url, key)
        self.finished = []

    def call(self, op, *args):
        accepted = super().call(op, *args)
        if op == "finish" and accepted:
            offer = args[0]["offer"]
            message = offer["message"]
            self.finished.append(
                (
                    int(message["task_id"]),
                    message["attempt_no"],
                    int(offer["lease_epoch"]),
                )
            )
        return accepted


class API:
    def __init__(self, client):
        self.client = client

    def call(self, case, path, body=None, key=None, status=200, code=None):
        response = self.client.request(
            "GET" if body is None else "POST",
            path,
            headers={"Idempotency-Key": key} if key else {},
            json=body,
        )
        result = check(response, status, code).json()
        if case != "submit":
            record(
                "http",
                test=case,
                path=path,
                status=response.status_code,
                code=code,
                request=response.headers["x-request-id"],
            )
        return result

    def submit(self, key):
        return self.call("submit", "tasks", BODY, key)


def emit(case, **fields):
    if case == "timing":
        record(
            case,
            mode=fields["mode"],
            iteration=fields["iteration"],
            pid=fields["worker_pid"],
            task=fields["queue_head"],
            ms=fields["ms"],
        )
    elif case in ("scheduler", "summary", "role_denied"):
        record(case, **fields)
    elif case == "all_offline":
        record(
            case,
            killed=fields["killed"],
            active_and_ready_unchanged=fields["before"] == fields["after"],
            cancelled=[row["root"]["root_id"] for row in fields["cancelled"]],
        )
    elif case == "takeover":
        record(
            case,
            renewals=fields["renewals"],
            delay_ms=fields["scan_delay_ms"],
            old_writes=fields["old_writes"],
            rejected=fields["stale_results"],
        )
    elif "claims" in fields:
        record(
            case,
            claims=len(fields["claims"]),
            accepted=sum(bool(x) for x in fields["claims"]),
        )
    else:
        record(case, passed=True)


def prepare(db, api):
    assert api.call("read", "conversations") == {"experts": [], "recent": []}
    before = counts(db)
    api.call("unconfigured", "tasks", BODY, "unconfigured", 404, "not_found")
    assert counts(db) == before and not any(before.values())
    record("unconfigured", experts=0, tasks=0, events=0)
    db.execute("""
        INSERT INTO resource(scope_id,kind,name) VALUES (1,'agent','lifecycle probe');
        INSERT INTO resource_version
        SELECT scope_id,resource_id,1,sha256('probe'),gen_random_uuid(),NULL FROM resource;
        INSERT INTO queue_policy(org_id,workspace_id,enabled,queue_limit,run_limit,isolation)
        VALUES (1,1,true,8,1,'probe')
    """)
    assert not api.call("read", "conversations")["experts"]
    api.call("no_pool", "tasks", BODY, "offline", 503, "executor_unavailable")


def limits(db, api):
    before = counts(db)
    db.execute("UPDATE queue_policy SET enabled=false")
    api.call("switch", "tasks", BODY, "closed", 409, "admission_closed")
    db.execute("UPDATE queue_policy SET enabled=true, isolation='sandbox'")
    api.call("incompatible", "tasks", BODY, "wrong-pool", 503, "executor_unavailable")
    assert counts(db) == before
    db.execute("UPDATE queue_policy SET isolation='probe',queue_limit=1")
    accepted = api.submit("last-slot")
    before = counts(db)
    api.call("full", "tasks", BODY, "full", 429, "queue_full")
    assert api.submit("last-slot") == accepted and counts(db) == before
    scenarios.cancel(api, accepted, "clear")
    scenarios.drained(db)
    db.execute("UPDATE queue_policy SET queue_limit=8")
    record("limits", rejected_writes=0, replay=True)


def invalidated(db, api, actor, cause):
    scenarios.beat(actor)
    receipt = api.submit(cause)
    old = scenarios.start(actor)
    with db.transaction():
        gate._invalidate(db, cause, receipt, old)
    try:
        before = scenarios.ledger(db, receipt["root_id"])
        actions = {op: actor.call(op, old) for op in ("start", "renew", "finish")}
        assert not any(actions.values())
        assert scenarios.ledger(db, receipt["root_id"]) == before
    finally:
        if cause == "member":
            db.execute("UPDATE membership SET enabled=true WHERE scope_id=1")
    scenarios.cancel(api, receipt, "clear-" + cause)
    scenarios.drained(db)
    record("invalidated", cause=cause, accepted=actions, writes=0)


def interrupt(db, api, lost, survivor):
    scenarios.beat(lost, survivor)
    receipt = api.submit("interrupt")
    root = receipt["root_id"]
    old = scenarios.start(lost)
    path = "tasks/" + root
    action = api.call("read", path)["allowed_actions"][0]
    due = scenarios.lease_row(db, root)[1]
    lost.kill()
    assert survivor.call("offer") is None
    offer = scenarios.eventually(lambda: survivor.call("offer", True))
    assert offer["message"] == old["offer"]["message"] and offer["lease_epoch"] == "2"
    assert survivor.call("claim", old["offer"]) is None
    current = survivor.call("claim", offer)
    assert current and survivor.call("start", current)
    claimed, _, epoch, attempt, _ = scenarios.lease_row(db, root)
    assert claimed >= due and (epoch, attempt) == (2, 1)
    assert not survivor.call("finish", old)
    cancelled = api.call("cancel", path + "/cancel", action, "stop")
    scenarios.drained(db)
    before = scenarios.ledger(db, root)
    assert api.submit("interrupt") == receipt
    assert api.call("replay_cancel", path + "/cancel", action, "stop") == cancelled
    api.call(
        "stale_cancel", path + "/cancel", action, "stop-again", 409, "stale_action"
    )
    for ticket in (old, current):
        for op in ("start", "renew", "finish"):
            assert not survivor.call(op, ticket)
    assert before == scenarios.ledger(db, root)
    assert before["root"]["state"] == before["task"]["state"] == "cancelled"
    assert survivor.call("offer") is None
    record(
        "killed",
        lost=lost.pid,
        survivor=survivor.pid,
        task=root,
        attempt=attempt,
        epoch=epoch,
        delay_ms=(claimed - due).total_seconds() * 1000,
        resubmitted=True,
        cancel_replayed=True,
        revived=False,
    )


def deliveries(db, actors):
    accepted = sorted(item for actor in actors for item in actor.finished)
    assert (
        accepted
        and accepted
        == db.execute("""
        SELECT task_id, attempt_no, lease_epoch FROM event WHERE kind='task.done'
        ORDER BY task_id,attempt_no,lease_epoch
    """).fetchall()
    )
    rows = db.execute("""
        SELECT task_id,attempt_no,coalesce(dispatches,0),count(*) FILTER(WHERE kind='task.claimed'),
               count(*) FILTER(WHERE kind='task.started'),count(*) FILTER(WHERE kind='task.done')
        FROM event LEFT JOIN (SELECT task_id,attempt_no,count(*) AS dispatches FROM outbox
            WHERE action='dispatch' AND consumed_at IS NOT NULL GROUP BY task_id,attempt_no
        ) o USING(task_id,attempt_no)
        GROUP BY task_id,attempt_no,dispatches ORDER BY task_id,attempt_no
    """).fetchall()
    assert rows and all(
        claims >= starts >= done and done <= dispatched <= 1
        for _, _, dispatched, claims, starts, done in rows
    )
    assert (
        db.execute("""SELECT NOT EXISTS(SELECT FROM task WHERE state NOT IN ('done','cancelled')),
              (SELECT count(*) FROM expert_output),(SELECT count(*) FROM model_call)""").fetchone()
        == (True, 0, 0)
    )
    record(
        "delivery",
        task_attempt_dispatch_claim_start_done=rows,
        dispatches=sum(x[2] for x in rows),
        done=len(accepted),
        control_plane_completions=0,
        max_per_attempt=max(x[-1] for x in rows),
        model_calls=0,
        expert_outputs=0,
    )


def run():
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
    ):
        check(
            client.post("auth/setup", json=credentials("owner") | {"setup_key": key}),
            201,
        )
        api = API(client)
        prepare(db, api)
        admin = make_conninfo(**db.info.get_parameters(), password=db.info.password)
        scheduler = LIVE["scheduler_role"](
            db, admin, os.environ["TASK_DATABASE_URL"], emit
        )
        with (
            LIVE["service"](scheduler, 9, scenarios.LEASE, emit) as (address, token),
            ObservedActor(address, token) as a,
            ObservedActor(address, token) as b,
        ):
            assert a.pid != b.pid and a.holder != b.holder
            record("workers", pids=[a.pid, b.pid], holders=[a.holder, b.holder])
            limits(db, api)
            scenarios.beat(a, b)
            scenarios.compete(db, a, b, api.submit, emit)
            scenarios.delivery(db, a, b, api.submit, emit)
            scenarios.measure(db, a, b, api.submit, emit)
            scenarios.takeover(db, a, b, api.submit, emit, 5)
            invalidated(db, api, a, "member")
            invalidated(db, api, b, "attempt")
            interrupt(db, api, a, b)
            with ObservedActor(address, token) as replacement:

                def removed():
                    return not db.execute(
                        "SELECT 1 FROM executor WHERE holder=%s", (a.holder,)
                    ).fetchone()

                scenarios.beat(b, replacement)
                scenarios.eventually(removed, timeout=12)
                scenarios.outage(db, b, replacement, api, BODY, api.submit, emit)
            deliveries(db, (a, b, replacement))
    record("PASS", shutdown=True)


if __name__ == "__main__":
    run()
