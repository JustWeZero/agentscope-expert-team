"""X27. Inspect the actual messages of delegated experts and current scoped results."""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/P3-06"))
from decisions import create, drive, emit, members, request, rows, step, submit, write

from app.identity import Rejected
from app.results.selection import delivered
from app.storage import Scope, scoped
from app.team.batch import Step
from app.team.replan import assess


def publish(state, doc):
    user = state.user
    aid = write(user, "agents", doc | {"model": state.model_ref}, 201)["id"]
    path = f"agents/{aid}"
    tag = user.get(path + "/draft").raise_for_status().headers["etag"]
    write(user, path + "/releases", {"name": "首版"}, tag=tag)
    return request(user, path + "/releases")["releases"][0] | {"agent_id": aid}


def selection(state):
    create(state)
    source = {"origin": "personal", "id": state.aid, "version": 1}
    target = publish(
        state,
        {"name": "核对员", "kind": "native", "instructions": "按收到的输入核对。"},
    )
    ref = {"origin": "personal", "id": target["agent_id"], "version": 1}
    sup = publish(
        state,
        {
            "name": "核对主管",
            "kind": "supervisor",
            "instructions": "分别核对。",
            "candidates": [source, ref],
            "team": {"common_conditions": ["日期", "文档版"]},
        },
    )
    return (
        {"mode": "supervisor", "resource_id": sup["resource_id"], "version": 1},
        source,
        ref,
    )


def actor(state, sid):
    return Scope(
        *state.admin.execute(
            "SELECT scope_id,org_id,workspace_id,principal_id FROM membership WHERE scope_id=%s",
            (sid,),
        ).fetchone()
    )


def exercise(state):
    target, source, ref = selection(state)
    root, _ = submit(state, target)
    known = {"日期": "2026-12-01", "文档版": 1}
    later = {"日期": "2026-12-02", "文档版": 2}

    def delegate(n, key, who, inputs, **extra):
        body = {"action": "delegate", **step(key, who, inputs=inputs, **extra)}
        drive(state, root, body, "waiting", epoch=n)
        assert rows(state, root)[-1][1] == "ready", rows(state, root)

    delegate(1, "甲", source, later)
    record = {"id": "00071", "amount": 123.45, "ok": False, "n": 0}
    a = drive(state, root, {"a/b": [{"~": record}], "conditions": known})
    sid = int(a.scope_id)
    delegate(2, "乙", ref, later)
    b = drive(state, root, {"conditions": later})
    selected = {
        name: {
            "task_id": a.task_id,
            "attempt_no": 1,
            "pointer": "/a~1b/0/~0/" + name,
            "type": kind,
        }
        for name, kind in (
            ("id", "string"),
            ("amount", "number"),
            ("ok", "boolean"),
            ("n", "integer"),
        )
    }
    other = state.admin.execute(
        "SELECT scope_id FROM membership WHERE workspace_id=%s AND scope_id<>%s AND enabled LIMIT 1",
        (int(state.public), sid),
    ).fetchone()[0]
    proposed = Step.model_validate(step("甲复核", ref, inputs=selected, reason="核对"))
    with scoped(state.db, actor(state, other)) as db:
        with pytest.raises(Rejected) as denied:
            delivered(db, sid, int(root), 1, rows(state, root)[0][0], [proposed])
        assert denied.value.code == "source_unavailable"
    emit("other_member", selection="denied")
    delegate(3, "甲复核", ref, known | selected, reason="依据甲仓回执核对")
    c = drive(state, root, {"conditions": known})
    actual = json.loads(
        state.model.book[0]["messages"][-1]["content"].split("步骤输入\n")[1]
    )
    assert (
        actual == known | record and actual["ok"] is False and type(actual["n"]) is int
    )
    delegate(
        4,
        "甲校验",
        ref,
        known,
        start_after=[{"task_id": c.task_id, "attempt_no": 1}],
        reason="新增校验",
    )
    d = drive(state, root, {"conditions": known})
    first, second, consumer, tail = [int(m.task_id) for m in (a, b, c, d)]
    links = state.admin.execute(
        """SELECT i.field_name,i.source_id,i.source_attempt,i.version,e.kind FROM selected_input i
           JOIN event e ON (e.scope_id,e.task_id,e.attempt_no,e.event_id)=(i.scope_id,i.source_id,i.source_attempt,i.artifact_id)
           WHERE i.target_id=%s""",
        (consumer,),
    ).fetchall()
    assert set(links) == {(field, first, 1, 1, "task.done") for field in record}
    emit(
        "received", values={k: actual[k] for k in record}, sources=len(links), version=1
    )
    with scoped(state.db, actor(state, sid)) as db:
        args = db, sid, int(root), 1
        assert db.execute(
            "SELECT action,reason FROM replan_branches WHERE task_id=%s", (consumer,)
        ).fetchone() == ("evidence", "依据甲仓回执核对")
        assert db.execute(
            "SELECT action FROM replan_branches WHERE task_id=%s", (tail,)
        ).fetchone() == ("instruction",)
        assert assess(*args).clarify == {first, second, consumer, tail}
        assert assess(*args).conditions[first] == known
        result = assess(*args, conditions=later)
        assert result.affected == {first, consumer, tail} and result.reusable == {
            second
        }
        assert assess(*args, conditions=known).affected == {second}
        for key in later:
            assert assess(*args, conditions=later | {key: None}).clarify == {second}
        lost = assess(*args, conditions=later, invalidated=[(first, 1)])
        assert lost.affected == {first, consumer, tail} and lost.reusable == {second}
        with pytest.raises(Rejected) as denied:
            assess(*args, invalidated=[(first, 2)])
        assert denied.value.code == "stale_predecessor"
        emit("conditions", conflict=4, changed=3, reused=1, stale="rejected")
    write(state.user, f"agents/{state.aid}/releases/1/disable", {})
    with scoped(state.db, actor(state, sid)) as db:
        lost = assess(db, sid, int(root), 1, conditions=later)
        assert lost.affected == {first, consumer, tail} and lost.reusable == {second}
        assert db.execute(
            "SELECT task_id FROM expert_output WHERE task_id=ANY(%s) AND final_request_id IS NOT NULL",
            ([second, consumer, tail],),
        ).fetchall() == [(second,)]
    emit("withdrawn", dependent_hidden=2, independent_readable=1)


def compare(state):
    target, source, ref = selection(state)
    date = {"日期": "2026-12-01", "文档版": 1}
    for kind, actual in (
        ("same", date),
        ("missing", {}),
        ("document", date | {"文档版": 2}),
        ("date", date | {"日期": "2026-12-02"}),
    ):
        root, _ = submit(state, target)
        drive(
            state,
            root,
            {"action": "delegate", **step("乙", ref, inputs=date)},
            "waiting",
        )
        b = drive(state, root, {"conditions": date})
        drive(
            state,
            root,
            {"action": "delegate", **step("甲", source, inputs=date)},
            "waiting",
            epoch=2,
        )
        a = drive(state, root, {"conditions": actual})
        sid = int(a.scope_id)
        with scoped(state.db, actor(state, sid)) as db:
            report = assess(db, sid, int(root), 1, conditions=date)
        assert int(b.task_id) in report.reusable
        if kind == "same":
            assert report.reusable == {int(a.task_id), int(b.task_id)}
        elif kind == "missing":
            assert report.clarify == {int(a.task_id)} and not report.affected
        else:
            assert report.affected == {int(a.task_id)} and not report.clarify
        drive(state, root, "两仓一致", "done" if kind == "same" else "waiting", epoch=3)
        verdict = state.admin.execute(
            "SELECT action FROM supervisor_decision WHERE task_id=%s AND decision_no=3",
            (rows(state, root)[0][0],),
        ).fetchone()[0]
        assert verdict == ("deliver" if kind == "same" else "revise")
        if kind != "same":
            state.admin.execute(
                "UPDATE task SET ready_at=clock_timestamp()+interval '1 hour' WHERE root_id=%s AND state='ready'",
                (int(root),),
            )
        emit(
            "actual_conditions",
            variant=kind,
            reused=len(report.reusable),
            affected=len(report.affected),
            clarify=len(report.clarify),
            verdict=verdict,
        )


if __name__ == "__main__":
    with members() as state:
        exercise(state)
    with members() as state:
        compare(state)
    emit("PASS")
