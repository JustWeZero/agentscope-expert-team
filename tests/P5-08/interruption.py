import argparse
import json
import logging
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from time import monotonic, perf_counter, sleep
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT),
    str(ROOT / "tests/e2e/external"),
    str(ROOT / "tests/P3-04/server"),
]

from mixed import business, members, publish, request, submit, targets, warehouse
from authority import response
from cluster import client
from entries import lab
from live import publish as native

from app.checkpoints import Store
from app.jobs import submit as job_submit
from app.models.broker import Broker
from app.models.gateway import Gateway
from app.sandbox.runtime import Runtime
from app.scheduler import queue
from contracts.worker import Ticket

import budget

KILLED = 86


def runtime(pool):
    return Runtime(
        pool,
        uuid4(),
        context=os.environ.get("AET_TEST_DOCKER_CONTEXT", "desktop-linux"),
        arch="amd64",
        agent_image=os.environ["AET_TEST_RUNNER_IMAGE"],
    )


def worker():
    data = json.load(sys.stdin)
    ticket = Ticket.model_validate_json(json.dumps(data["ticket"]))
    store = Store(client(), os.environ["TEST_P112_BUCKET"])
    box_runtime = runtime(UUID(data["pool_id"]))

    def kill_before_send(*args, **kwargs):
        prepare(*args, **kwargs)
        os._exit(KILLED)

    def kill_after_send(*args, **kwargs):
        os._exit(KILLED)

    prepare = job_submit.ledger.prepare
    injections = {
        "before_send": patch.object(job_submit.ledger, "prepare", kill_before_send),
        "after_send": patch.object(job_submit, "_accept", kill_after_send),
        "none": patch.object(job_submit.ledger, "prepare", prepare),
    }
    with (
        psycopg.connect(data["dsn"], autocommit=True) as db,
        patch.object(budget, "Runtime", return_value=box_runtime),
        injections[data["fault"]],
    ):
        budget.sandbox_run(
            None,
            db,
            Gateway(Broker("live", [])),
            store,
            ticket.offer.message.root_id,
            data["outcome"],
            claimed=ticket,
            external=data["outcome"] == "tool_unknown",
        )
    print(json.dumps({"pid": os.getpid(), "epoch": ticket.offer.lease_epoch}))


def claim(state, root, *, seconds):
    holder = lab.dual.slot(state.admin)
    offer = queue.scan(state.db, holder)
    assert offer and offer.message.root_id == root
    ticket = queue.claim(state.db, holder, offer, timedelta(seconds=seconds))
    assert ticket and queue.apply(state.db, holder, ticket, "start")
    return ticket


def run(state, ticket, pool_id, *, fault="none", outcome="waiting"):
    process = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", __file__, "--worker"],
        input=json.dumps(
            {
                "dsn": state.dsn,
                "ticket": ticket.model_dump(mode="json"),
                "pool_id": str(pool_id),
                "fault": fault,
                "outcome": outcome,
            }
        ),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf8",
        timeout=120,
    )
    if fault != "none":
        assert process.returncode == KILLED, process.stderr[-5000:]
        return None
    assert process.returncode == 0, process.stderr[-5000:]
    return json.loads(process.stdout.splitlines()[-1])


def evidence(state, root):
    return state.admin.execute(
        """SELECT j.job_id,j.operation_id,j.state,o.observation,j.receipt_id,o.receipt_ref
           FROM external_job j JOIN operation o USING (operation_id)
           WHERE j.root_id=%s""",
        (int(root),),
    ).fetchone()


def calls(peer, operation, tool):
    return [
        item
        for item in business(peer)
        if item["tool"] == tool and item["arguments"].get("operation_id") == str(operation)
    ]


def reclaim(state, pool):
    started = perf_counter()
    until = monotonic() + 35
    while state.admin.execute("SELECT 1 FROM active_leases").fetchone():
        assert monotonic() < until, "expired lease still occupies a slot"
        sleep(0.10)
    lease_ms = (perf_counter() - started) * 1000
    manager = runtime(pool)
    while manager._ids(None):
        assert monotonic() < until, "dead executor's container was not reclaimed"
        manager.reap()
        sleep(0.10)
    return lease_ms


def exercise(state, peer, target, fault):
    state.model.book.clear()
    _, task = submit(state.user, target | {"mode": "mention"}, "按原号核对一次调拨。")
    root = task["root_id"]
    first, second = uuid4(), uuid4()
    with response(
        state,
        [
            ("start_job", {"arguments": {"quantity": 11}}),
            ("ask_user", {"question": "请确认已收悉回执。"}),
        ],
    ):
        previous = claim(state, root, seconds=12)
        assert previous.offer.lease_epoch == "1"
        try:
            run(state, previous, first, fault=fault)
            job, operation, phase, observation, receipt, proof = evidence(state, root)
            expected = "prepared" if fault == "before_send" else "sending"
            assert phase == observation == expected and receipt is None and proof is None
            assert len(calls(peer, operation, "transfer")) == (0 if fault == "before_send" else 1)
            assert len(state.model.book) == 1
            assert state.admin.execute(
                "SELECT state,lease_epoch,holder FROM task WHERE root_id=%s",
                (int(root),),
            ).fetchone() == ("running", 1, str(previous.holder))
        finally:
            lease_ms = reclaim(state, first)

        started = perf_counter()
        current = claim(state, root, seconds=90)
        assert current.offer.lease_epoch == "2" and current.holder != previous.holder
        assert not queue.apply(state.db, previous.holder, previous, "renew")
        result = run(
            state,
            current,
            second,
            outcome="waiting" if fault == "before_send" else "tool_unknown",
        )
        resume_ms = (perf_counter() - started) * 1000
        assert result["epoch"] == "2"
        assert not state.admin.execute("SELECT 1 FROM active_leases").fetchone()
        assert not runtime(second)._ids(None)

    assert len(calls(peer, operation, "transfer")) == 1
    if fault == "before_send":
        assert evidence(state, root)[2:4] == ("accepted", "accepted")
        assert len(state.model.book) == 2
        assert request(state.user, f"tasks/{root}")["state"] == "waiting"
    else:
        assert evidence(state, root)[2:] == ("stopped", "sending", None, None)
        assert len(state.model.book) == 1
        assert request(state.user, f"tasks/{root}")["state"] == "failed"
        peer.complete(operation)
        repaired = request(state.user, f"jobs/{job}/repair", {})
        assert repaired["operation_id"] == str(operation) and repaired["state"] == "succeeded"
        assert evidence(state, root)[3] == "succeeded" and evidence(state, root)[5] is not None
        assert len(calls(peer, operation, "transfer")) == 1
        assert len(calls(peer, operation, "status")) == 1
        assert request(state.user, f"tasks/{root}")["state"] == "failed"
    print(
        json.dumps(
            {
                "fault": fault,
                "epoch": result["epoch"],
                "submitted": 1,
                "lease_ms": round(lease_ms, 3),
                "resume_ms": round(resume_ms, 3),
            }
        ),
        flush=True,
    )


def main():
    logging.disable(logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--samples", type=int, default=1)
    parser.add_argument("--fault", choices=("before_send", "after_send"))
    args = parser.parse_args()
    if args.worker:
        worker()
        return
    if args.samples < 1:
        parser.error("--samples must be positive")
    if "AET_TEST_RUNNER_IMAGE" not in os.environ:
        image = ROOT / "deploy/runner/offline/runner-amd64.id"
        os.environ["AET_TEST_RUNNER_IMAGE"] = image.read_text().strip()
    with warehouse("jobs") as peer, members() as state, targets(peer):
        lab.dual.slot(state.admin)
        ref = publish(state.user, peer, mode="jobs")
        _, target = native(
            state,
            kind="native",
            name="中断后核对原调拨",
            job_connection=ref,
            instructions="只提交一项作业并核实原回执。",
            tools=[{"name": key} for key in ("start_job", "read_job", "ask_user")],
        )
        for _ in range(args.samples):
            for fault in (args.fault,) if args.fault else ("before_send", "after_send"):
                exercise(state, peer, target, fault)


if __name__ == "__main__":
    main()
