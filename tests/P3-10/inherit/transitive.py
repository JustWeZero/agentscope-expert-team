"""An upstream field loses authorization while its immediate consumer is available."""

import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(TESTS / "P3-08"))
from flow import (
    actor,
    drive,
    emit,
    members,
    request,
    rows,
    selection,
    step,
    submit,
    write,
)

from app.storage import scoped


def exercise(state):
    db, user = state.admin, state.user
    target, source, consumer = selection(state)
    root, _ = submit(state, target)
    condition = {"日期": "2026-12-01", "文档版": 1}
    drive(
        state,
        root,
        {"action": "delegate", **step("甲", source, inputs=condition)},
        "waiting",
    )
    first = drive(state, root, {"conditions": condition, "id": "00071"})
    picked = {
        "task_id": first.task_id,
        "attempt_no": 1,
        "pointer": "/id",
        "type": "string",
    }
    second = step(
        "乙", consumer, inputs=condition | {"编号": picked}, reason="按甲的编号核对"
    )
    drive(state, root, {"action": "delegate", **second}, "waiting", epoch=2)
    downstream = drive(state, root, {"conditions": condition, "数量": 7})
    drive(state, root, "已核对", epoch=3)
    goal = request(user, f"tasks/{root}/goal")
    (item,) = [x for x in goal["items"] if x["task_id"] == downstream.task_id]
    ref = {k: item[k] for k in ("artifact_id", "version", "task_id", "attempt_no")}
    options = target | {"conversation_id": goal["conversation_id"]}
    pins = dict(source_root_id=root, source_revision_no=1, sources=[ref])
    preview = request(user, "chat/preview", options | {"instance": {"mode": "new"}, "source": pins})
    options.pop("mode")
    payload = options | pins | {
        "command": "reopen",
        "message": "按乙的核对答复另开",
        "fingerprint": preview["fingerprint"],
    }
    new = write(user, f"tasks/{root}/reopen", payload)["root_id"]
    path = f"tasks/{new}/goal"
    assert len(request(user, path)["inputs"]) == 1
    member = actor(state, int(first.scope_id))
    assert (
        db.execute(
            """UPDATE native_binding n SET revoked_at=clock_timestamp() FROM task t
           WHERE (n.scope_id,n.resource_id,n.version)=(t.scope_id,t.resource_id,t.version)
             AND t.task_id=%s AND n.name='calculate'""",
            (int(first.task_id),),
        ).rowcount
        == 1
    )
    with scoped(db, member):
        assert db.execute(
            """SELECT count(*),goal_valid(%s,%s) FROM goal_material
               WHERE (scope_id,root_id)=(%s,%s)""",
            (int(first.scope_id), int(new)) * 2,
        ).fetchone() == (1, False)
    assert user.get(path).status_code == 409
    drive(state, new, "不应投递", "authorization_changed")
    assert not state.model.book and len(rows(state, new)) == 1
    emit(
        "upstream_revoked",
        selected_directly=1,
        direct_grant=True,
        dependency_available=False,
        goal=409,
        model_calls=0,
    )


if __name__ == "__main__":
    with members() as state:
        exercise(state)
    emit("PASS")
