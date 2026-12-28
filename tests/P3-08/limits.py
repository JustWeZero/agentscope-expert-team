"""Check both X27 limits against the actual number of accepted child requests."""

import json

from flow import create, drive, emit, members, rows, step, submit


def exercise(state):
    from decisions import supervisor

    create(state)
    ref = {"origin": "personal", "id": state.aid, "version": 1}
    target = supervisor(state, ref)
    root, _ = submit(state, target)
    drive(state, root, {"action": "delegate", **step("来源", ref)}, "waiting")
    large = "甲" * 10664
    source = drive(state, root, {"id": "003", "full": large, "over": large + "x"})
    pick = {
        "task_id": source.task_id,
        "attempt_no": 1,
        "pointer": "/id",
        "type": "string",
    }

    def downstream():
        return state.admin.execute(
            """SELECT count(*) FROM model_call m JOIN task t USING(scope_id,task_id)
               JOIN delegated_tools d ON (d.scope_id,d.target_id)=(t.scope_id,t.task_id)
               WHERE t.root_id=%s""",
            (int(root),),
        ).fetchone()[0]

    def check(number, key, inputs, allow):
        start = downstream()
        before = len(rows(state, root))
        action = {
            "action": "delegate",
            **step(key, ref, reason="按回执查验", inputs=inputs),
        }
        msg = drive(state, root, action, "waiting", epoch=number)
        after = rows(state, root)
        assert len(after) - before == int(allow), (key, after)
        decision = state.admin.execute(
            "SELECT action FROM supervisor_decision WHERE task_id=%s ORDER BY decision_no DESC LIMIT 1",
            (int(msg.task_id),),
        ).fetchone()
        assert decision == ("delegate" if allow else "revise",)
        if allow:
            assert after[-1][1] == "ready"
            drive(state, root, "已接收")
            data = state.model.book[0]["messages"][-1]["content"].split("步骤输入\n")[1]
            if key == "32":
                assert json.loads(data) == {str(idx): "003" for idx in range(32)}
            else:
                assert len(data.encode()) == 32000 and json.loads(data) == {"x": large}
        else:
            assert after[0][1] == "ready" and all(
                status == "done" for _, status in after[1:]
            )
        calls = downstream() - start
        assert calls == int(allow)
        emit("selection_limit", case_name=key, downstream=calls)

    check(2, "33", {str(n): pick for n in range(33)}, False)
    check(3, "32", {str(n): pick for n in range(32)}, True)
    check(4, "32001", {"x": pick | {"pointer": "/over"}}, False)
    check(5, "32000", {"x": pick | {"pointer": "/full"}}, True)
    check(6, "type", {"x": pick | {"type": "integer"}}, False)
    drive(state, root, "已完成", epoch=7)
    root, _ = submit(state, target)
    check(1, "foreign_root", {"x": pick}, False)
    drive(state, root, "无法引用", epoch=2)


if __name__ == "__main__":
    with members() as state:
        exercise(state)
    emit("PASS")
