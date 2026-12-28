"""X24 and G08 using the ordinary member's scope, including explicit read-only follow-up."""

from decisions import (
    create,
    drive,
    emit,
    lab,
    members,
    request,
    rows,
    step,
    submit,
    supervisor,
)
from scopes import API, draft, publish, target, write


def summary(state):
    create(state)
    selected = supervisor(
        state,
        dict(origin="personal", id=state.aid, version=1),
        team={"mode": "summary_only"},
    )
    root, _ = submit(state, selected)
    drive(state, root, "独立答复")
    assert not state.model.book[0].get("tools")
    source, _ = submit(state, state.selection)
    path = f"tasks/{source}/message-subscriptions"

    def follow(mode):
        write(state.user, path, dict(recipient_root_id=root, mode=mode), method="PUT")

    follow("passive")
    drive(state, source, "受托原文")
    db = state.admin
    assert not db.execute("SELECT FROM supervisor_summary").fetchone()
    follow("follow")
    follow("follow")
    (new,) = db.execute(
        "SELECT root_id FROM supervisor_summary JOIN task USING(scope_id,task_id)"
    ).fetchall()
    assert str(new[0]) != root
    drive(state, str(new[0]), "来源为专家答复")
    assert "受托原文" in str(state.model.book[0]) and not state.model.book[0].get(
        "tools"
    )
    assert db.execute("SELECT count(*) FROM delegated_tools").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM tool_call").fetchone() == (0,)
    emit("summary", passive=0, explicit=1, tools=0, delegations=0)


def shared(state):
    owner, user, db = state.owner, state.user, state.admin
    lab.dual.slot(db)
    item = write(
        owner,
        API,
        dict(
            kind="native",
            name="仓管",
            model=state.model_ref,
            instructions="版本一",
            tools=[{"name": "calculate"}],
        ),
        201,
    )["id"]
    publish(owner, item, "第一版")
    ref = dict(origin="shared", id=item, version=1)
    sup = write(
        owner,
        API,
        dict(
            kind="supervisor", name="共享主管", model=state.model_ref, candidates=[ref]
        ),
        201,
    )["id"]
    publish(owner, sup, "主管初版")
    selection = target(user, sup) | dict(mode="supervisor")
    old, _ = submit(state, selection)
    for aid, changes in (
        (item, dict(instructions="版本二")),
        (sup, dict(candidates=[ref | {"version": 2}])),
    ):
        doc, tag = draft(owner, aid)
        write(
            owner, f"{API}/{aid}/draft", doc["content"] | changes, method="PUT", tag=tag
        )
        publish(owner, aid, "第二版")
    for v, root in [(1, old), (2, None)]:
        if root is None:
            selection = target(user, sup, v) | dict(mode="supervisor")
            root, _ = submit(state, selection)
        pin = ref | dict(version=v)
        drive(state, root, dict(action="delegate", **step("核对", pin)), "waiting")
        assert [s for _, s in rows(state, root)] == ["waiting", "ready"]
        assert request(user, f"tasks/{root}")["state"] == "active"
        msg = drive(
            state, root, "实有十二件", tools=[("calculate", {"expression": "3*4"})]
        )
        assert int(msg.version) == v and ("版本一" if v == 1 else "版本二") in str(
            state.model.book
        )
        assert "12" in state.model.book[-1]["messages"][-1]["content"]
        drive(state, root, "合计十二件", resumed=True)
        assert "实有十二件" in str(state.model.book)
        assert db.execute(
            "SELECT action FROM supervisor_decision JOIN task USING(scope_id,task_id) WHERE root_id=%s ORDER BY decision_no",
            (int(root),),
        ).fetchall() == [("delegate",), ("deliver",)]
        emit("shared", version=v, member=True, calculator=12, finals=1)
    root, _ = submit(state, selection)
    before = db.execute("SELECT count(*) FROM delegated_tools").fetchone()
    write(owner, f"{API}/{item}/releases/2/disable", {})
    from app.scheduler import queue

    holder = lab.dual.slot(db)
    if queue.scan(state.db, holder):
        drive(state, root, "越权", "authorization_changed")
    assert db.execute("SELECT count(*) FROM delegated_tools").fetchone() == before
    emit("revoked", new_children=0)


if __name__ == "__main__":
    with members() as state:
        summary(state)
        shared(state)
    emit("PASS")
