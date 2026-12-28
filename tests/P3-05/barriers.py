"""X25. Reject a cycle, then admit three siblings, one per dependency mode."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "P3-06"))
from decisions import create, drive, emit, members, rows, step, submit, supervisor


def check(state):
    create(state)
    ref = dict(origin="personal", id=state.aid, version=1)
    root, _ = submit(state, supervisor(state, ref, team={}))
    db = state.admin
    a = step("开始", ref, start_after=[{"index": 3}])
    b = step("准备", ref, submit_after=[{"index": 3}])
    c = step("先行", ref)
    proposal = dict(action="delegate", **a, additional_steps=[b, c])
    invalid = proposal | dict(
        additional_steps=[b, c | dict(start_after=[{"index": 1}])]
    )
    drive(state, root, invalid, "waiting")
    assert len(rows(state, root)) == 1
    assert db.execute("SELECT count(*) FROM delegation_batch").fetchone() == (0,)
    assert (
        "循环" in db.execute("SELECT feedback FROM supervisor_decision").fetchone()[0]
    )
    drive(state, root, proposal, "waiting", resumed=True)
    original = rows(state, root)
    assert [s for _, s in original] == ["waiting", "waiting", "ready", "ready"], (
        original
    )
    parent, start, prepare, independent = [i for i, _ in original]
    msg = drive(state, root, "已准备", "waiting")
    assert int(msg.task_id) == prepare
    assert not db.execute(
        "SELECT FROM event WHERE task_id=%s AND kind='task.done'", (prepare,)
    ).fetchone()
    assert db.execute("SELECT count(*) FROM operation").fetchone() == (0,)
    parked = [s for _, s in rows(state, root)]
    assert parked == ["waiting", "waiting", "waiting", "ready"]
    assert [tool["function"]["name"] for tool in state.model.book[0]["tools"]] == [
        "calculate"
    ]
    assert int(drive(state, root, "先行完工").task_id) == independent
    assert [s for _, s in rows(state, root)] == ["ready", "ready", "ready", "done"]
    emit("barriers", cycle_children=0, before_release=parked, early_writes=0)
    completed = set()
    for _ in range(6):
        from app.scheduler import queue
        from authority import lab

        holder = lab.dual.slot(db)
        offer = queue.scan(state.db, holder)
        if not offer:
            break
        tid = int(offer.message.task_id)
        epoch = int(offer.lease_epoch)
        if tid == parent:
            final = len(completed) == 2
            drive(state, root, "整理完毕", "done" if final else "waiting", epoch=epoch)
        else:
            assert tid in (start, prepare) and tid not in completed
            drive(state, root, "开始完工", epoch=epoch)
            assert len(state.model.book) == int(tid == start)
            completed.add(tid)
    assert [s for _, s in rows(state, root)] == ["done"] * 4, rows(state, root)
    assert db.execute(
        "SELECT body FROM expert_output WHERE task_id=%s AND final_request_id IS NOT NULL",
        (prepare,),
    ).fetchall() == [("已准备",)]
    emit("unblocked", children=3, prepared_model_replays=0, status="PASS")


if __name__ == "__main__":
    with members() as state:
        check(state)
