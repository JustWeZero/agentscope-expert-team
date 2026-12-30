"""X28-01 typed pins, concurrent replay, missing material and withdrawal."""

import sys
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "P3-07"))

from scenario07 import drive, emit, members, once, request, rows, step, write
from scenario10 import EXTRA, MESSAGE, TEXT, assign, complete, failed, finish, partial


def subset(data, *keys):
    return {k: data[k] for k in keys}


def prepare(state, root, *, attach=False, strip_file=False):
    user = state.user
    path = f"tasks/{root}"
    goal = request(user, path + "/goal")
    assert goal["can_reopen"]
    (item,) = goal["items"]
    pin = subset(item, "task_id", "attempt_no", "artifact_id", "version")
    pin["files"] = [subset(f, "file_id", "version") for f in item["files"]]
    assert len(pin["files"]) == 1
    if strip_file:
        pin["files"] = []
    pins = dict(source_root_id=root, source_revision_no=goal["revision_no"], sources=[pin])
    selection = subset(state.team, "version", "resource_id")
    if attach:
        draft = write(
            user,
            "chat/attachments",
            selection
            | {
                "name": "甲仓.txt",
                "mime": "text/plain",
                "content": b64encode(EXTRA.encode()).decode(),
            },
            201,
        )
        selection.update(
            draft_id=draft["draft_id"],
            attachments=[subset(draft, "file_id", "version")],
        )
    selection["conversation_id"] = goal["conversation_id"]
    approval = request(
        user,
        "chat/preview",
        selection | {"mode": "supervisor", "instance": {"mode": "new"}, "source": pins},
    )
    return path + "/reopen", selection | pins | {
        "command": "reopen",
        "message": "补齐甲仓文件" if attach else EXTRA,
        "fingerprint": approval["fingerprint"],
    }


def feedback(state, root):
    action, message = state.admin.execute(
        "SELECT action,feedback FROM supervisor_decision WHERE task_id=%s ORDER BY decision_no DESC LIMIT 1",
        (rows(state, root)[0][0],),
    ).fetchone()
    assert action == "revise" and message and len(rows(state, root)) == 1
    return message


def replay(state):
    user, db = state.user, state.admin
    old = partial(state)
    original = request(user, f"tasks/{old}")
    path, body = prepare(state, old, attach=True)
    (pin,) = body["sources"]
    (file,) = pin["files"]
    previous = f"files/{old}/{file['file_id']}"
    assert (
        write(user, previous, {"expected_version": 1, "text": "未选用的新版"})[
            "version"
        ]
        == 2
    )
    key = once()
    barrier = Barrier(2, timeout=10)

    def reopen():
        barrier.wait()
        return write(user, path, body, key=key)

    with ThreadPoolExecutor(2) as workers:
        a, b = [workers.submit(reopen) for _ in range(2)]
        receipt = a.result()
        assert receipt == b.result() == write(user, path, body, key=key)
    new = receipt["root_id"]
    wrong = body | {"sources": [pin | {"files": [file | {"version": 2}]}]}
    assert (
        write(user, path, wrong, 409, key=key)["error"]["code"]
        == "idempotency_conflict"
    )
    assert write(user, path, wrong, 409)["error"]["code"] == "source_changed"
    write(state.owner, path, body, 404)
    assert state.owner.get(previous + "/1/preview").status_code == 404
    assert user.get(f"files/{new}/{file['file_id']}/1/preview").status_code == 404
    assert db.execute(
        "SELECT count(*) FROM goal_origin WHERE source_root_id=%s", (int(old),)
    ).fetchone() == (1,)
    assign(state, new, "甲", additional_steps=[step("乙", state.refs[1])])
    assert "重复派工" in feedback(state, new)
    attached = str(state.model.book[0]["messages"])
    assert EXTRA in attached and TEXT in attached and "未选用的新版" not in attached
    complete(state, new, epoch=2)
    result = request(user, f"tasks/{new}")
    assert result["answer"] == MESSAGE and len(result["sources"]) == 2
    assert not result["unmet_requirements"]
    assert {(s["key"], s["root_id"]) for s in result["sources"]} == {
        ("甲", new),
        ("乙", old),
    }
    for source in result["sources"]:
        options = request(user, f"tasks/{source['root_id']}/results")["items"]
        assert any(
            (item["artifact_id"], item["version"]) == (source["ref"], source["version"])
            for item in options
        )
    assert user.get(previous + "/1/preview").text == TEXT
    after = request(user, f"tasks/{old}")
    fields = (
        "state",
        "partial",
        "sources",
        "unmet_requirements",
        "final_result_ref",
        "instance_id",
    )
    assert subset(after, *fields) == subset(original, *fields)
    assert result["instance_id"] != after["instance_id"]
    assert db.execute(
        "SELECT count(*) FROM work_access WHERE file_id=%s", (int(file["file_id"]),)
    ).fetchone() == (1,)
    assert sorted(
        db.execute(
            """SELECT t.root_id,d.step_key,count(*) FROM task t JOIN delegated_tools d
                         ON (t.scope_id,t.task_id)=(d.scope_id,d.target_id)
                         WHERE t.root_id=ANY(%s) GROUP BY 1,2 ORDER BY 1,2""",
            ([int(old), int(new)],),
        ).fetchall()
    ) == sorted([(int(old), "甲", 1), (int(old), "乙", 1), (int(new), "甲", 1)])
    emit(
        "reopened",
        repeat_submissions=3,
        created=1,
        same_key_changed_version=409,
        wrong_version=409,
        other_user=404,
        cross_tree=404,
        selected_version=1,
        current_version=2,
        old_unchanged=True,
        old_reads=1,
        duplicate_batch_children=0,
        redone=["甲"],
        open_sources=2,
    )
    return old, new


def missing(state, old, *, strip_file):
    path, body = prepare(state, old, strip_file=strip_file)
    new = write(state.user, path, body)["root_id"]
    assign(state, new, "甲")
    issue = feedback(state, new)
    term = "文件" if strip_file else "输出"
    assert term in issue, issue
    drive(state, new, MESSAGE, "waiting", epoch=2)
    assert term in feedback(state, new)
    drive(state, new, {"action": "partial"}, epoch=3)
    result = request(state.user, f"tasks/{new}")
    assert result["partial"] and not result["answer"]
    assert any(term in gap["reason"] for gap in result["unmet_requirements"])
    emit(
        "incomplete",
        variant="no_file" if strip_file else "null_output",
        repeated=0,
        full_delivery=False,
    )


def revoke(state, old, new):
    user = state.user
    path, body = prepare(state, old)
    accepted = write(user, path, body)["root_id"]
    task = rows(state, old)[1][0]
    assert (
        state.admin.execute(
            """UPDATE native_binding n SET revoked_at=clock_timestamp() FROM task t
           WHERE (t.scope_id,t.resource_id,t.version)=(n.scope_id,n.resource_id,n.version)
             AND t.task_id=%s AND n.name='file_read'""",
            (task,),
        ).rowcount
        == 1
    )
    assert write(user, path, body, 409)["error"]["code"] == "source_changed"
    assert user.get(f"tasks/{accepted}/goal").status_code == 409
    result = request(user, f"tasks/{new}")
    assert (
        not result["answer"]
        and not result["sources"]
        and not result["final_result_ref"]
    )
    drive(state, accepted, "无效", "authorization_changed")
    assert not state.model.book
    assert not request(user, f"tasks/{accepted}")["final_result_ref"]
    emit(
        "withdrawn",
        new_request=409,
        previously_accepted=409,
        model_calls=0,
        exposed_refs=0,
    )


if __name__ == "__main__":
    with members() as state:
        old, new = replay(state)
        missing(state, old, strip_file=True)
        missing(state, finish(state, failed(state, value=None)), strip_file=False)
        revoke(state, old, new)
    emit("PASS")
