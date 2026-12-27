"""Authenticated API and actual streaming connections on disposable PostgreSQL."""

import json
import sys
from uuid import uuid4

from fixtures import pending, seed
from measure import environment


def body(question):
    return {
        k: v
        for k, v in question.items()
        if k not in ("recipient_id", "text", "conversation_id")
    } | {"command": "reply", "answer": "第一批"}


def key():
    return {"Idempotency-Key": uuid4().hex}


def request(user, method, path, expected=200, **kw):
    response = user.request(method, path, **kw)
    assert response.status_code == expected, (path, response.status_code, response.text)
    if response.content:
        return response.json()


def event(lines):
    return json.loads(next(line[6:] for line in lines if line.startswith("data: ")))


def submit(user, cid=None):
    payload = {
        "command": "submit",
        "resource_id": "1",
        "version": 1,
        "message": "恢复测试",
    }
    if cid:
        payload["conversation_id"] = cid
    return request(user, "POST", "tasks", headers=key(), json=payload)


def check(db, user, emit):
    path = "conversations/1"
    initial = request(user, "GET", path)
    first = seed(db, 1)
    q = request(user, "GET", "questions")["questions"]
    assert (
        len(q) == 1 and q[0]["question_id"] == first and q[0]["conversation_id"] == "1"
    )
    waiting = request(user, "GET", path)
    assert (
        waiting["questions"][0]["text"] == q[0]["text"]
        and waiting["state"] == "waiting"
    )
    assert waiting["activity"][-1]["kind"] == "question.waiting"
    action = "tasks/1/replies"
    reply = body(q[0])
    for k in (
        "revision_no",
        "attempt_no",
        "wait_version",
        "task_id",
        "question_id",
        "root_id",
    ):
        request(
            user,
            "POST",
            action,
            409,
            headers=key(),
            json=reply | {k: 100 if type(reply[k]) is int else "100"},
        )
    request(user, "POST", action, 422, headers=key(), json=reply | {"command": "tool"})
    with user.stream(
        "GET",
        path + "/stream",
        headers={"Last-Event-ID": initial["cursor"]},
        params={"after": "987"},
    ) as stream:
        assert stream.status_code == 200
        lines = stream.iter_lines()
        item = event(lines)
        assert (
            item["kind"] == "question.waiting" and item["previous"] == initial["cursor"]
        )
        headers = key()
        receipt = request(user, "POST", action, headers=headers, json=reply)
        assert request(user, "POST", action, headers=headers, json=reply) == receipt
        request(
            user,
            "POST",
            action,
            409,
            headers=headers,
            json=reply | {"answer": "第二批"},
        )
        request(user, "POST", action, 409, headers=key(), json=reply)
        resumed = event(lines)
        assert (
            resumed["kind"] == "question.resumed"
            and resumed["previous"] == item["event_id"]
        )
        assert not request(user, "GET", "questions")["questions"]
        assert db.execute(
            "SELECT count(*) FROM outbox WHERE consumed_at IS NULL"
        ).fetchone() == (1,)
        emit(
            "resumed", events=[item, resumed], matching_receipt=True, invalid_replies=9
        )
        before = pending(db, 1)
        detail = request(user, "GET", path)
        assert detail["pending_count"] == 1 and detail["verification_ids"] == [before]
        pending(db, 1, queryable=False)
        seed(db, 1, version=2)
        late = body(request(user, "GET", "questions")["questions"][0])
        request(user, "DELETE", path, 204)
        reset = event(lines)
        while "code" not in reset:
            reset = event(lines)
        assert reset == {"v": 1, "code": "access_lost"} and not any(lines)
    for target in (
        path,
        path + "/events",
        path + "/stream",
        "tasks/1",
        "tasks/1/events",
        "tasks/1/stream",
        "organizations/1/workspaces/1/tasks/1/snapshot.json",
        "task-receipts/" + receipt["receipt_id"],
    ):
        request(user, "GET", target, 404)
    request(user, "POST", action, 404, headers=headers, json=reply)
    request(user, "POST", action, 404, headers=key(), json=late)
    request(
        user,
        "POST",
        "tasks",
        404,
        headers={"Idempotency-Key": "submit18"},
        json={
            "command": "submit",
            "resource_id": "1",
            "version": 1,
            "message": "X04 controlled download",
        },
    )
    assert not request(user, "GET", "conversations")["recent"]
    assert not request(user, "GET", "questions")["questions"]
    assert db.execute(
        "SELECT count(*),count(query_ref) FROM verification"
    ).fetchone() == (2, 1)
    for table in (
        "task",
        "outbox",
        "event",
        "question",
        "operation",
        "intent",
        "root_task",
        "conversation",
    ):
        assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
    emit("deleted", before=1, retained=2, active_streams=0, attempts=0)


def gap_and_revocation(db, user, emit):
    original = submit(user)
    path = "conversations/" + original["conversation_id"]
    root = "tasks/" + original["root_id"]
    snapshot = request(user, "GET", root)
    after = {"after": snapshot["cursor"]}
    with user.stream("GET", path + "/stream", params=after) as stream:
        assert stream.status_code == 200
        lines = stream.iter_lines()
        assert next(lines) == ": connected"
        with db.transaction():

            def append(kind):
                return db.execute(
                    """INSERT INTO event(scope_id,task_id,attempt_no,kind)
                       VALUES (1,%s,1,%s) RETURNING event_id""",
                    (int(snapshot["task"]["task_id"]), kind),
                ).fetchone()[0]

            missing = append("simulated.progress")
            tail = append("simulated.retained")
            db.execute("DELETE FROM event WHERE event_id=%s", (missing,))
        assert event(lines) == {"v": 1, "code": "cursor_invalid"} and not any(lines)
    for target in (path, root):
        request(user, "GET", target + "/events", 409, params=after)
        request(user, "GET", target + "/stream", 409, params={"after": missing})
    fresh = request(user, "GET", path)
    assert fresh["cursor"] == str(tail)
    seed(db, original["root_id"])
    stale = body(request(user, "GET", "questions")["questions"][0])
    cancel = request(user, "GET", root)["allowed_actions"][0]
    request(user, "POST", root + "/cancel", headers=key(), json=cancel)
    request(user, "POST", root + "/replies", 409, headers=key(), json=stale)
    assert not request(user, "GET", "questions")["questions"]
    late = append("expert.delta")
    db.execute(
        """INSERT INTO expert_output(scope_id,task_id,attempt_no,event_id,body)
           VALUES(1,%s,1,%s,'LATE_SENTINEL')""",
        (int(snapshot["task"]["task_id"]), late),
    )
    stopped = request(user, "GET", path)
    assert stopped["state"] == "cancelled" and "LATE_SENTINEL" not in str(stopped)
    with user.stream(
        "GET", path + "/stream", params={"after": fresh["cursor"]}
    ) as stream:
        lines = stream.iter_lines()
        following = submit(user, original["conversation_id"])
        items = [event(lines) for _ in range(4)]
        assert [i["kind"] for i in items] == [
            "question.waiting",
            "task.cancelled",
            "expert.delta",
            "task.submitted",
        ]
        assert items[-1]["root_id"] == following[
            "root_id"
        ] and "LATE_SENTINEL" not in str(items)
        assert [i["previous"] for i in items] == [fresh["cursor"]] + [
            i["event_id"] for i in items[:-1]
        ]
        next_turn = request(user, "GET", path)
        assert (
            next_turn["root_id"] == following["root_id"]
            and next_turn["history"][0]["state"] == "cancelled"
        )
        emit(
            "gap",
            missing=missing,
            reloaded=tail,
            continuity=[(i["previous"], i["event_id"]) for i in items],
        )
        seed(db, following["root_id"])
        pending_question = body(request(user, "GET", "questions")["questions"][0])
        assert event(lines)["kind"] == "question.waiting"
        db.execute("UPDATE membership SET enabled=false WHERE scope_id=1")
        assert event(lines) == {"v": 1, "code": "access_lost"} and not any(lines)
        assert db.execute(
            "SELECT count(*) FROM question WHERE closed_at IS NULL"
        ).fetchone() == (0,)
        assert user.get(path).status_code in (403, 404)
        assert user.get("questions", headers={"X-Workspace-Id": "1"}).status_code == 403
        assert user.post(
            "tasks/" + following["root_id"] + "/replies",
            headers=key(),
            json=pending_question,
        ).status_code in (403, 404)
        emit("revoked", closed=True, open_questions=0, late_dispatches=0)


if __name__ == "__main__":
    with environment(sys.argv[1]) as (_, db, user, _, emit):
        check(db, user, emit)
        gap_and_revocation(db, user, emit)
