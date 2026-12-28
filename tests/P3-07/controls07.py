"""Verify question addressing before and after the model's next turn."""

import runpy
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

from scenario07 import (
    ROOT,
    ask,
    delegate,
    drive,
    emit,
    guide,
    lab,
    members,
    once,
    pair,
    reply,
    request,
    rows,
    setup,
    step,
    stop,
    submit,
    write,
)

from app.operations import Evidence, read, verify
from app.storage import Scope, scoped


def reverse(state):
    root, a, b = pair(state)
    path = f"tasks/{root}"
    user = state.user
    epoch = request(user, path)["stop_epoch"]
    body = guide(b, epoch, "单位固定为箱")
    for delta in (
        {"task_id": a["task_id"]},
        {"attempt_no": b["attempt_no"] + 1},
        {"wait_version": b["wait_version"] + 1},
        {"revision_no": b["revision_no"] + 1},
    ):
        write(user, path + "/guides", body | delta, 409)
        write(user, path + "/replies", reply(b, "错答") | delta, 409)
    write(state.owner, path + "/replies", reply(b, "越权"), 404)
    write(user, path + "/replies", reply(b, "通知") | {"command": "tool"}, 422)
    key = once()
    queued = write(user, path + "/guides", body, key=key)
    assert (
        queued["state"] == "queued"
        and write(user, path + "/guides", body, key=key) == queued
    )
    assert request(user, path)["questions"] == [a, b]
    answer = reply(b, "乙仓十六箱")
    k = once()
    with ThreadPoolExecutor(2) as pool:
        keys = [k, once()]
        replies = [
            pool.submit(user.post, path + "/replies", json=answer, headers=key)
            for key in keys
        ]
        results = [r.result() for r in replies]
        assert sorted(r.status_code for r in results) == [200, 409]
        idx = next(i for i, r in enumerate(results) if r.status_code == 200)
        receipt, k = results[idx].json(), keys[idx]
    assert write(user, path + "/replies", answer, key=k) == receipt
    write(user, path + "/replies", answer, 409)
    write(user, path + "/guides", body, 409)
    assert request(user, path)["questions"] == [a]
    msg = drive(state, root, "乙仓已完成", resumed=True)
    assert msg.task_id == b["task_id"] and len(state.model.book) == 1
    assert all(
        text in str(state.model.book) for text in (answer["answer"], body["message"])
    )
    assert request(user, path)["inputs"][0]["state"] == "applied"
    assert rows(state, root)[1][1] == "waiting"
    stop(state, root, a["task_id"], "all")
    emit(
        "guide",
        waiting=True,
        applied=1,
        child_model_calls=1,
        concurrent_replies=[200, 409],
    )


def parent_stop(state):
    root = delegate(state, step("甲仓", state.refs[0]))
    parent, child = rows(state, root)
    assert stop(state, root, parent[0], "attempt") == [str(parent[0])]
    assert rows(state, root) == [(parent[0], "cancelled"), child]
    assert request(state.user, f"tasks/{root}")["state"] == "active"
    drive(state, root, "保留的兄弟结果")
    assert rows(state, root) == [(parent[0], "cancelled"), (child[0], "done")]
    assert request(state.user, f"tasks/{root}")["state"] == "cancelled"
    emit("supervisor_stop", child="done", root="cancelled")


def follow(state):
    root, _ = submit(state, state.direct)
    ask(state, root, "先确认数量")
    path = f"tasks/{root}"
    view = request(state.user, path)
    (q,) = view["questions"]
    body = next(a for a in view["allowed_actions"] if a["command"] == "follow_up")
    queued = write(state.user, path + "/follow-ups", body | {"message": "稍后再清点"})
    assert queued["state"] == "queued"
    assert request(state.user, path)["questions"] == [q]
    stop(state, root, q["task_id"], "all")
    write(state.user, path + "/replies", reply(q, "迟到"), 409)
    assert request(state.user, path)["inputs"][0]["state"] == "discarded"
    emit("follow", kept_waiting=True, late_reply=409)


def late(state):
    for tools in ([], [("calculate", {"expression": "1+2"})]):
        root, _ = submit(state, state.direct)
        task = rows(state, root)[0][0]
        original = lab.original_chat

        def cancel(*args, root=root, task=task, original=original):
            assert stop(state, root, task, "attempt") == [str(task)]
            original(*args)

        with patch.object(lab, "original_chat", cancel):
            drive(state, root, "迟到的完成", "lost", tools=tools)
        view = request(state.user, f"tasks/{root}")
        assert view["state"] == "cancelled" and not view["answer"]
        assert state.admin.execute(
            "SELECT count(*) FROM tool_call WHERE task_id=%s AND started_at IS NOT NULL",
            (task,),
        ).fetchone() == (0,)
        assert state.admin.execute("SELECT count(*) FROM active_leases").fetchone() == (
            0,
        )
    emit("late_model", started_tools=0, late_finals=0, leases=0)


def uncertain(state):
    root, _ = submit(state, state.direct)
    path = f"tasks/{root}"
    task = rows(state, root)[0][0]
    db = state.admin
    scope = Scope(
        *db.execute(
            "SELECT scope_id,org_id,workspace_id,principal_id FROM membership JOIN root_task USING(scope_id) WHERE root_id=%s",
            (int(root),),
        ).fetchone()
    )
    pending = runpy.run_path(str(ROOT / "tests/P1-23/server/fixtures.py"))["pending"]
    with scoped(db, scope):
        ref = pending(db, int(root))
    (before,) = request(state.user, path)["verification"]
    stop(state, root, task, "all")
    (after,) = request(state.user, path)["verification"]
    assert before == after and after["observation"] == "unknown"
    op = read(db, scope, int(after["operation_id"])).operation
    assert str(op.binding.query_ref) == ref
    lookups = []

    def lookup(target):
        lookups.append(target)
        return Evidence(target, "succeeded", uuid4())

    for _ in range(2):
        assert verify(db, op, lookup).observation == "succeeded"
    view = request(state.user, path)
    assert (
        lookups == [op]
        and view["state"] == "cancelled"
        and not view["answer"]
        and not view["verification"]
    )
    emit("uncertain", retained=True, lookups=len(lookups), root=view["state"])


if __name__ == "__main__":
    with members() as state:
        setup(state)
        parent_stop(state)
        reverse(state)
        follow(state)
        late(state)
        uncertain(state)
    emit("summary", status="PASS")
