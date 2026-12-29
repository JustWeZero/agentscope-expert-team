import asyncio
import sys
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "docs/verification/p4"))

from entries import (
    business,
    lab,
    members,
    publish,
    request,
    submit,
    targets,
    warehouse,
    write,
)

from app.checkpoints import Checkpoints
from app.connectors.capabilities import CapabilityDenied
from app.gateway import Turn
from app.jobs import state as job_state
from app.jobs.submit import start
from app.runner.recovery import UnknownOperation, verify_operations
from app.scheduler import query, queue
from contracts.agents import ConnectionRef


def begin(lab_state, connection, *, read_only=False):
    body = {
        "kind": "native",
        "name": "只读调拨专员" if read_only else "独立调拨专员",
        "instructions": "按授权启动作业。",
        "model": lab_state.model_ref,
        "tools": [{"name": "start_job"}, {"name": "read_job"}],
        "job_connection": connection,
    }
    holder = lab.dual.slot(lab_state.admin)
    actor = lab_state.user
    aid = write(actor, "agents", body, 201)["id"]
    path = f"agents/{aid}"
    draft = actor.get(path + "/draft").raise_for_status()
    write(
        actor,
        path + "/releases",
        {"name": "独立调拨专员第一版"},
        tag=draft.headers["etag"],
    )

    if read_only:
        plan = request(
            actor,
            "trials/plan",
            {
                "agent_id": aid,
                "revision": 2,
                "mode": "live",
                "message": "准备调拨。",
                "read_only": True,
            },
            201,
        )
        launched = write(actor, "trials", {"plan_id": plan["plan_id"], "message": "准备调拨。"}, 201)
    else:
        (release,) = request(actor, path + "/releases")["releases"]
        target = {
            "mode": "mention",
            "resource_id": release["resource_id"],
            "version": 1,
        }
        _, launched = submit(actor, target, "准备调拨。")
    offer = queue.scan(lab_state.db, holder)
    assert offer and offer.message.root_id == launched["root_id"]
    ticket = queue.claim(lab_state.db, holder, offer, timedelta(minutes=2))
    assert ticket and queue.apply(lab_state.db, holder, ticket, "start")
    checkpoint = Checkpoints(lab_state.db, holder, ticket, None)
    assert checkpoint.begin(1, sha256(b"two independent job calls").digest())
    return Turn(lab_state.db, holder, ticket, lab_state.gateway.broker)


async def exercise(lab_state, mcp):
    connection = publish(lab_state.user, mcp, mode="jobs")
    ref = ConnectionRef.model_validate(connection)
    turn = begin(lab_state, connection)

    async def send(call_id, quantity):
        return await start(
            turn,
            ref,
            {"quantity": quantity},
            reply_id="reply-1",
            call_id=call_id,
            step_no=1,
        )

    first = await send("one", 3)
    second = await send("two", 4)
    assert first["kind"] == second["kind"] == "job_handle"
    assert first["job_id"] != second["job_id"]
    assert await send("one", 3) == first
    try:
        await send("one", 5)
    except CapabilityDenied:
        pass
    else:
        raise AssertionError("changed arguments reused an accepted job")

    stored = lab_state.admin.execute(
        """SELECT job_id,arguments,receipt,accepted_at,next_poll_at
           FROM external_job ORDER BY operation_id"""
    ).fetchall()
    assert len(stored) == 2
    transfers = business(mcp)
    assert [row["tool"] for row in transfers] == ["transfer", "transfer"]
    for (job_id, args, receipt, accepted, due), event, handle in zip(
        stored,
        transfers,
        (first, second),
        strict=True,
    ):
        assert str(job_id) == handle["job_id"]
        assert job_state.unpack(job_id, "arguments", args) == event["arguments"]
        assert job_state.unpack(job_id, "receipt", receipt)["id"] == event["ref"]
        assert due - accepted == timedelta(seconds=2)

    verify_operations(turn, None)
    mcp.fault("mismatch")
    for _ in range(2):
        try:
            await send("missing-receipt", 5)
        except UnknownOperation:
            pass
        else:
            raise AssertionError("unmatched acceptance became a handle")
    assert [row["tool"] for row in business(mcp)].count("transfer") == 3
    assert lab_state.admin.execute("SELECT state FROM external_job ORDER BY operation_id").fetchall() == [
        ("accepted",),
        ("accepted",),
        ("unknown",),
    ]
    try:
        verify_operations(turn, None)
    except UnknownOperation:
        pass
    else:
        raise AssertionError("accepted sibling jobs bypassed the unresolved write guard")

    current = stored[0][4] - timedelta(milliseconds=1)

    def clock():
        return current

    with (
        psycopg.connect(lab_state.dsn, autocommit=True) as worker_1,
        psycopg.connect(lab_state.dsn, autocommit=True) as worker_2,
    ):
        assert not await query.run_once(worker_1, clock=clock)
        current = max(row[4] for row in stored)
        mcp.fault("limited")
        claimed = await asyncio.gather(
            query.run_once(worker_1, clock=clock), query.run_once(worker_2, clock=clock)
        )
        assert sum(claimed) == 1
        assert business(mcp)[-1]["http_status"] == 429
        assert lab_state.admin.execute(
            "SELECT failures,next_poll_at FROM external_job WHERE job_id=%s",
            (first["job_id"],),
        ).fetchone() == (1, current + timedelta(seconds=2))

        mcp.fault("ok")
        current += timedelta(milliseconds=2999)
        assert not await query.run_once(worker_2, clock=clock)
        current += timedelta(milliseconds=1)
        assert await query.run_once(worker_2, clock=clock)
        assert lab_state.admin.execute("SELECT state FROM external_job ORDER BY operation_id").fetchall() == [
            ("accepted",),
            ("running",),
            ("unknown",),
        ]
        assert lab_state.admin.execute(
            "SELECT state FROM task WHERE task_id=%s",
            (turn.key[1],),
        ).fetchone() == ("running",)

        current += timedelta(milliseconds=999)
        assert not await query.run_once(worker_1, clock=clock)
        current += timedelta(seconds=2)
        lab_state.admin.execute(
            "UPDATE external_job SET deadline_at=%s WHERE job_id=%s",
            (current, first["job_id"]),
        )
        mcp.complete(second["operation_id"])
        assert await query.run_once(worker_2, clock=clock)
        assert await query.run_once(worker_1, clock=clock)
        assert lab_state.admin.execute("SELECT state FROM external_job ORDER BY operation_id").fetchall() == [
            ("timed_out",),
            ("succeeded",),
            ("unknown",),
        ]
        assert [row["tool"] for row in business(mcp)] == [
            "transfer",
            "transfer",
            "transfer",
            "status",
            "status",
            "status",
        ]

    read_only = begin(lab_state, connection, read_only=True)
    try:
        await start(
            read_only,
            ref,
            {"quantity": 6},
            reply_id="read-only",
            call_id="denied",
            step_no=1,
        )
    except CapabilityDenied:
        pass
    else:
        raise AssertionError("read-only trial submitted a write")
    assert [row["tool"] for row in business(mcp)].count("transfer") == 3


if __name__ == "__main__":
    with members() as lab_state, warehouse("jobs") as mcp, targets(mcp):
        asyncio.run(exercise(lab_state, mcp))
        print("P5-01/02 PASS", flush=True)
