"""Publish the first child's sealed checkpoint during the supervisor HTTP response."""

import sys
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import psycopg

TESTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(TESTS / "P3-07"))
from scenario07 import delegate, drive, emit, lab, members, request, rows, setup, step

from app.catalog.space_models import for_execution
from app.checkpoints import Checkpoints
from app.gateway import Turn
from app.runner.recovery import restore
from app.scheduler import queue


def sealed(state):
    first, second = state.refs
    root = delegate(
        state, step("甲仓", first, submit_after=[{"index": 2}]), step("乙仓", second)
    )
    parent, a, b = [i for i, _ in rows(state, root)]
    assert int(drive(state, root, "甲仓七箱", "waiting").task_id) == a
    assert int(drive(state, root, "乙仓五箱").task_id) == b
    assert rows(state, root) == [(parent, "ready"), (a, "ready"), (b, "done")]
    return root, parent, a, b


def release(state, holder, expected, db):
    offer = queue.scan(db, holder)
    assert offer and int(offer.message.task_id) == expected, offer
    ticket = queue.claim(db, holder, offer, timedelta(seconds=120))
    assert ticket and queue.apply(db, holder, ticket, "start")
    turn = Turn(db, holder, ticket, state.gateway.broker)
    with turn.authorized() as scope:
        turn.broker = for_execution(db, scope, turn.msg, state.gateway).broker
    expert, prompt = turn.read()
    cp = Checkpoints(db, holder, ticket, state.store)
    assert restore(turn, cp, expert, prompt, None) is None
    return turn.epoch


def exercise(state):
    root, parent, a, b = sealed(state)
    db = state.admin
    holder = lab.dual.slot(db)
    original = lab.original_chat
    published = []

    def during(*args):
        published.append(worker.submit(release, state, holder, a, other))
        wait(published, timeout=10)
        original(*args)

    with (
        psycopg.connect(state.dsn, autocommit=True) as other,
        ThreadPoolExecutor(1) as worker,
        patch.object(lab, "original_chat", during),
    ):
        try:
            decision = drive(state, root, "不能交付的旧答复", "waiting", resumed=True)
        finally:
            assert len(published) == 1 and published[0].result(timeout=5) == 2
    assert int(decision.task_id) == parent
    assert "甲仓七箱" not in str(state.model.book) and "乙仓五箱" in str(
        state.model.book
    )
    assert rows(state, root) == [(parent, "ready"), (a, "done"), (b, "done")]
    path = f"tasks/{root}"
    assert not request(state.user, path)["answer"]
    assert db.execute(
        "SELECT count(*) FROM outbox WHERE task_id=%s AND action='dispatch' AND consumed_at IS NULL",
        (parent,),
    ).fetchone() == (1,)
    # No listener is running. A normal scan must find the one remaining batch.
    assert int(drive(state, root, "甲乙共十二箱", epoch=3).task_id) == parent
    assert all(s in str(state.model.book) for s in ("甲仓七箱", "乙仓五箱"))
    assert request(state.user, path)["answer"] == "甲乙共十二箱"
    receipts = db.execute(
        """SELECT child_id,receipt_no,received_at,batch_started_at,batched_at
             FROM supervisor_receipt WHERE task_id=%s ORDER BY receipt_no""",
        (parent,),
    ).fetchall()
    assert [r[0] for r in receipts] == [b, a]
    assert receipts[0][3] != receipts[1][3]
    decisions = db.execute(
        "SELECT action,through_id FROM supervisor_decision WHERE task_id=%s ORDER BY decision_no",
        (parent,),
    ).fetchall()
    assert decisions == [
        ("delegate", 0),
        ("revise", receipts[0][1]),
        ("deliver", receipts[1][1]),
    ]
    assert db.execute(
        "SELECT count(*) FROM expert_output WHERE task_id=%s AND final_request_id IS NOT NULL",
        (parent,),
    ).fetchone() == (1,)
    assert db.execute(
        "SELECT count(*) FROM model_call WHERE task_id IN (%s,%s)", (a, b)
    ).fetchone() == (2,)
    assert queue.scan(state.db, holder) is None
    emit(
        "boundary",
        decisions=decisions,
        order=["乙", "甲"],
        final_count=1,
        child_calls=2,
        timing=[[v.isoformat() for v in r[2:]] for r in receipts],
    )


if __name__ == "__main__":
    with members() as user:
        setup(user)
        exercise(user)
    emit("PASS")
