"""Bound an explicit read-only follow-up, including while the worker is offline."""

import argparse
from time import sleep

from race import drive, emit, members, request, setup
from scenario07 import release, submit, write


def run(state, timeout):
    # Legacy definitions cannot shorten the independent receipt window.
    window = 60
    _, rid = release(
        state,
        "只读主管",
        kind="supervisor",
        candidates=state.refs,
        team={"mode": "summary_only"},
        limits={"timeout_seconds": timeout},
    )
    root, _ = submit(state, {"mode": "supervisor", "resource_id": rid, "version": 1})
    task = int(drive(state, root, "接收汇总").task_id)
    db = state.admin
    texts = ["第一仓可用", "第二仓到货", "第三仓已售罄"]
    sources = []

    def subscribe(source, mode):
        write(
            state.user,
            f"tasks/{source}/message-subscriptions",
            {"recipient_root_id": root, "mode": mode},
            method="PUT",
        )

    for _ in texts:
        source, _ = submit(state, state.direct)
        subscribe(source, "follow")
        subscribe(source, "follow")
        sources.append(source)
    assert not db.execute("SELECT FROM supervisor_summary").fetchone()
    for source, label in zip(sources[:2], texts[:2], strict=True):
        assert drive(state, source, label).root_id == source
    deadline = db.execute(
        "SELECT created_at+%s*interval '1 second' FROM task_message_follow_up WHERE recipient_task_id=%s",
        (window, task),
    ).fetchone()[0]
    while db.execute("SELECT clock_timestamp()<%s", (deadline,)).fetchone()[0]:
        sleep(0.04)
    assert drive(state, sources[2], texts[2]).root_id == sources[2]
    batches = db.execute(
        """SELECT f.follow_up_id,t.root_id,f.sealed_at,f.consumed_at,f.created_at
                          FROM task_message_follow_up f JOIN supervisor_summary s USING(scope_id,follow_up_id)
                          JOIN task t USING(scope_id,task_id) WHERE f.recipient_task_id=%s ORDER BY 1""",
        (task,),
    ).fetchall()
    assert (
        len(batches) == 2
        and batches[0][2]
        and not batches[1][2]
        and not any(b[3] for b in batches)
    )
    stamps = db.execute(
        """SELECT d.follow_up_id,d.received_at,d.batched_at FROM task_message_delivery d
                         WHERE d.recipient_task_id=%s ORDER BY delivery_id""",
        (task,),
    ).fetchall()
    assert [s[0] for s in stamps] == [batches[0][0], batches[0][0], batches[1][0]]
    assert all(0 <= (s[2] - s[1]).total_seconds() <= window for s in stamps)
    for idx, batch in enumerate(batches):
        assert all(
            0 <= (s[2] - batch[4]).total_seconds() <= window
            for s in stamps
            if s[0] == batch[0]
        )
        drive(state, str(batch[1]), "按来源汇总")
        assert len(state.model.book) == 1 and not state.model.book[0].get("tools")
        assert [s in str(state.model.book) for s in texts] == (
            [True, True, False] if not idx else [False, False, True]
        )
    assert db.execute(
        "SELECT count(*) FROM task_message_follow_up WHERE consumed_at IS NOT NULL"
    ).fetchone() == (2,)
    assert not db.execute(
        "SELECT FROM delegated_tools UNION ALL SELECT FROM tool_call"
    ).fetchone()
    assert request(state.user, f"tasks/{root}")["answer"] == "接收汇总"
    emit(
        "summary_batches",
        timeout_ms=timeout * 1000,
        window_ms=int(window * 1000),
        batches=[s[0] for s in stamps],
        opened=[b[4].isoformat() for b in batches],
        times=[[v.isoformat() for v in s[1:]] for s in stamps],
        tools=0,
        answers=2,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--timeout", choices=(12, 180), type=int, default=12)
    args = parser.parse_args()
    with members() as state:
        setup(state)
        run(state, args.timeout)
    emit("PASS")
