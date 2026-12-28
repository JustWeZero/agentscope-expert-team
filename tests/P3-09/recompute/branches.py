"""Recompute through supervisor decisions and inspect every new dispatch and receipt."""

import json
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(TESTS / "P3-08"), str(TESTS / "P3-07"), str(TESTS / "e2e/p2")]
from authority import meter, remember
from flow import drive, emit, members, rows, selection, step, submit
from scenario07 import lab, stop

from app.scheduler import queue

EARLY = {"日期": "2026-12-01", "文档版": 1}
LATE = {"日期": "2026-12-02", "文档版": 2}
REASON = "依据甲的实报日期对齐"


def decide(state, root, answer, outcome="waiting"):
    parent = rows(state, root)[0][0]
    epoch = state.admin.execute(
        "SELECT lease_epoch+1 FROM task WHERE task_id=%s", (parent,)
    ).fetchone()[0]
    msg = drive(state, root, answer, outcome, epoch=epoch)
    assert int(msg.task_id) == parent
    return state.admin.execute(
        "SELECT action,feedback FROM supervisor_decision WHERE task_id=%s ORDER BY decision_no DESC LIMIT 1",
        (parent,),
    ).fetchone()


def branch(state, root, key, ref, actual, *, tools=(), **extra):
    proposal = step(key, ref, inputs=EARLY, **extra)
    action = decide(state, root, {"action": "delegate", **proposal})
    assert action[0] == "delegate", action
    child = drive(state, root, {"conditions": actual, "id": "old-0031"}, tools=tools)
    return int(child.task_id)


def recompute(tid, attempt=1):
    return {
        "action": "recompute",
        "basis": {"task_id": str(tid), "attempt_no": attempt},
        "reason": REASON,
    }


def evidence(db, tasks):
    return db.execute(
        """SELECT t.task_id,t.attempt_no,o.event_id,o.body,s.inputs,d.instruction,
                  (SELECT count(*) FROM model_call m WHERE m.task_id=t.task_id)
           FROM task t JOIN delegation_step s USING(scope_id,task_id)
           JOIN expert_output o USING(scope_id,task_id,attempt_no)
           JOIN delegated_tools d ON (d.scope_id,d.target_id)=(t.scope_id,t.task_id)
           WHERE t.task_id=ANY(%s) AND t.state='done' AND o.final_request_id IS NOT NULL
           ORDER BY t.task_id""",
        (tasks,),
    ).fetchall()


def rejected(state, root, label, proposal):
    before = rows(state, root)
    calls = state.admin.execute("SELECT count(*) FROM model_call").fetchone()[0]
    result, feedback = decide(state, root, proposal)
    assert result == "revise" and feedback, (label, result, feedback)
    assert rows(state, root) == before
    delta = state.admin.execute("SELECT count(*) FROM model_call").fetchone()[0] - calls
    assert delta == 1 and len(state.model.book) == 1
    emit("rejected", variant=label, children=0, downstream=delta - 1)


def original(state, team, select):
    target, source, ref = team
    root, _ = submit(state, target)
    basis = branch(state, root, "甲", ref, LATE)
    old = branch(state, root, "乙", source, EARLY)
    pin = {"task_id": str(old), "attempt_no": 1}
    if select:
        picked = pin | {"pointer": "/id", "type": "string"}
        proposal = step(
            "丙", ref, inputs=EARLY | {"编号": picked}, reason="按乙仓编号查验"
        )
        assert decide(state, root, {"action": "delegate", **proposal})[0] == "delegate"
        dependent = int(drive(state, root, {"conditions": LATE}).task_id)
        assert "old-0031" in state.model.book[0]["messages"][-1]["content"]
    else:
        dependent = branch(state, root, "丙", ref, LATE, start_after=[pin])
    independent = branch(state, root, "丁", ref, LATE)
    return root, [basis, old, dependent, independent]


def replacements(db, root):
    return db.execute(
        """SELECT s.replaces,s.replaced_attempt,s.task_id,s.inputs,d.read_only,s.reason
           FROM delegation_step s JOIN delegated_tools d ON (d.scope_id,d.target_id)=(s.scope_id,s.task_id)
           WHERE s.root_id=%s AND s.replaces IS NOT NULL ORDER BY s.replaces""",
        (int(root),),
    ).fetchall()


def exercise(state, team, select, foreign=None):
    root, prior = original(state, team, select)
    basis, old, dependent, independent = prior
    db = state.admin
    before = evidence(db, prior)
    assert [row[0] for row in before] == [basis, old, dependent, independent]
    assert all(row[-1] == 1 for row in before)
    assert db.execute(
        "SELECT read_only FROM delegated_tools WHERE target_id=%s", (old,)
    ).fetchone() == (False,)
    if foreign:
        rejected(state, root, "other_root", recompute(foreign))
    else:
        rejected(state, root, "wrong_attempt", recompute(basis, 2))
        rejected(state, root, "unknown_task", recompute(99999999))
    request = recompute(basis)
    action = decide(state, root, request)
    fresh = replacements(db, root)
    assert [r[0] for r in fresh] == ([old] if select else [old, dependent]), (
        action,
        fresh,
    )
    first = fresh[0][2]
    msg = drive(state, root, {"conditions": LATE, "id": "new-0071"})
    assert int(msg.task_id) == first
    assert [t["function"]["name"] for t in state.model.book[0]["tools"]] == [
        "calculate"
    ]
    if select:
        action = decide(state, root, request)
        fresh = replacements(db, root)
        assert [r[0] for r in fresh] == [old, dependent], (action, fresh)
    else:
        offer = queue.scan(state.db, lab.dual.slot(db))
        assert offer
        if int(offer.message.task_id) == rows(state, root)[0][0]:
            decide(state, root, {"action": "wait"})
    second = fresh[1][2]
    audit = db.execute(
        """SELECT basis_id,basis_attempt,affected FROM supervisor_decision
           WHERE task_id=%s AND action='recompute' ORDER BY decision_no""",
        (rows(state, root)[0][0],),
    ).fetchall()
    expected = [(basis, 1, [old, dependent])]
    if select:
        expected.append((basis, 1, [dependent]))
    assert audit == expected, audit
    for _, attempt, _, inputs, read_only, reason in fresh:
        assert attempt == 1 and read_only and reason == REASON
        assert all(inputs[k] == v for k, v in LATE.items())
    assert db.execute(
        "SELECT source_id,source_attempt,target_attempt,phase FROM task_barrier WHERE target_id=%s",
        (second,),
    ).fetchall() == [(first, 1, 1, "start_after")]
    assert int(drive(state, root, {"conditions": LATE}).task_id) == second
    message = state.model.book[0]["messages"][-1]["content"]
    assert "old-0031" not in message
    if select:
        inputs = json.loads(message.split("步骤输入\n")[-1])
        assert inputs["编号"] == "new-0071"
        assert db.execute(
            """SELECT i.source_id,i.source_attempt,i.artifact_id=o.event_id FROM selected_input i
               JOIN expert_output o ON (o.scope_id,o.task_id,o.attempt_no)=(i.scope_id,i.source_id,i.source_attempt)
               WHERE i.target_id=%s AND o.final_request_id IS NOT NULL""",
            (second,),
        ).fetchall() == [(first, 1, True)]
    rejected(state, root, "superseded", recompute(old))
    rejected(state, root, "already_aligned", request)
    assert decide(state, root, "已按同一日期核对。", "done")[0] == "deliver"
    assert evidence(db, prior) == before
    assert len(rows(state, root)) == 7 and all(
        status == "done" for _, status in rows(state, root)
    )
    assert db.execute(
        "SELECT source_id FROM task_barrier WHERE target_id=%s", (dependent,)
    ).fetchall() == [(old,)]
    assert not meter(state)
    emit(
        "recompute",
        dependent_already_aligned=True,
        dependency="selected" if select else "direct",
        replaced=2,
        reused=2,
        original_results=len(before),
        anchor_calls=before[0][-1],
        unrelated_calls=before[3][-1],
        new_number=select,
        read_only=True,
        writes=0,
        reason_saved=True,
        audited_rounds=len(audit),
    )
    return basis


def unsafe(state, team):
    target, source, ref = team
    for variant in ("unknown", "written"):
        root, _ = submit(state, target)
        basis = branch(state, root, "甲", ref, {} if variant == "unknown" else LATE)
        tools = [remember("single")] if variant == "written" else []
        branch(state, root, "乙", source, EARLY, tools=tools)
        before = meter(state)
        assert before == ([("native_memory", 1)] if tools else [])
        rejected(state, root, variant, recompute(basis))
        assert meter(state) == before and not replacements(state.admin, root)
        stop(state, root, rows(state, root)[0][0], "all")
    emit("original_write", writes=1, replayed=0)


if __name__ == "__main__":
    with members() as state:
        team = selection(state)
        basis = exercise(state, team, False)
        exercise(state, team, True, basis)
        unsafe(state, team)
    emit("PASS")
