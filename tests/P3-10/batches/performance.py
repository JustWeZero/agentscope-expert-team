"""Measure first valid supervisor claims after two real sibling failure receipts."""

import subprocess
from datetime import timedelta
from statistics import median
from time import sleep

from race import TESTS, Turn, delegate, emit, lab, members, queue, rows, setup, step
from scenario07 import stop

BASE = "a036022"


def ticket(state, holder):
    db = state.db
    offer = queue.scan(db, holder)
    assert offer
    claimed = queue.claim(db, holder, offer, timedelta(seconds=120))
    assert claimed and queue.apply(db, holder, claimed, "start")
    return claimed


def run(state, fn, now, *, cross=False):
    db = state.admin
    db.execute(fn)
    a, b = state.refs
    root = delegate(state, step("甲仓", a), step("乙仓", b))
    parent, *children = [i for i, _ in rows(state, root)]
    holders = [lab.dual.slot(db) for _ in range(3)]
    turns = [
        Turn(state.db, h, ticket(state, h), state.gateway.broker) for h in holders[:2]
    ]
    assert [t.key[1] for t in turns] == children
    for i, turn in enumerate(reversed(turns)):
        if i and cross:
            sleep(0.34)
        with turn.authorized() as scope:
            turn.publish(scope, reason="model_unavailable")
    received = ticket(state, holders[2])
    assert int(received.offer.message.task_id) == parent
    timing = db.execute(
        """SELECT eligible_at,claimed_at,started_at FROM scheduler_dispatch_timing WHERE task_id=%s AND lease_epoch=2""",
        (parent,),
    ).fetchone()
    assert timing and timing[0] <= timing[1] <= timing[2]
    stamps = db.execute(
        """SELECT child_id,received_at,batch_started_at,batched_at FROM supervisor_receipt WHERE task_id=%s ORDER BY receipt_no""",
        (parent,),
    ).fetchall()
    assert [s[0] for s in stamps] == children[::-1]
    assert not db.execute(
        "SELECT 1 FROM expert_output WHERE task_id=ANY(%s) AND (body IS NOT NULL OR final_request_id IS NOT NULL)",
        (children,),
    ).fetchone()
    assert not queue.scan(state.db, holders[0])
    stop(state, root, parent, "all")
    sample = {
        "claim_ms": round((timing[1] - timing[0]).total_seconds() * 1000, 3),
        "eligible": timing[0].isoformat(),
        "claimed": timing[1].isoformat(),
    }
    if now:
        assert (stamps[0][2] != stamps[1][2]) == cross
        assert all(
            s[2] <= s[1] <= s[3] <= s[2] + timedelta(milliseconds=300) for s in stamps
        )
        sample.update(batches=[[v.isoformat() for v in s[1:]] for s in stamps])
    return sample


def main():
    sql = subprocess.check_output(
        ["git", "show", BASE + ":db/migrations/0055_supervisor.sql"], cwd=TESTS.parent
    ).decode()
    start = sql.index("CREATE FUNCTION deliver_supervisor_receipt()")
    old = sql[start : sql.index("$$;", start) + 3].replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"
    )
    with members() as state:
        setup(state)
        current = state.admin.execute(
            "SELECT pg_get_functiondef('deliver_supervisor_receipt()'::regprocedure)"
        ).fetchone()[0]
        emit("closed_window", sample=run(state, current, True, cross=True))
        data = {BASE: [], "candidate": []}
        for i in range(6):
            for label in data if i % 2 else reversed(data):
                item = run(
                    state,
                    current if label == "candidate" else old,
                    label == "candidate",
                )
                if i:
                    data[label].append(item)
        med = {k: median(s["claim_ms"] for s in v) for k, v in data.items()}
        emit(
            "scheduling",
            samples=data,
            median_ms=med,
            ratio=round(med["candidate"] / med[BASE], 3),
        )
    emit("PASS")


if __name__ == "__main__":
    main()
