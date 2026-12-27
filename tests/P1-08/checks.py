import hashlib
import json
import os
import statistics
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import httpx
import psycopg
from pydantic import ValidationError

from app import api
from contracts import tasks

SAMPLES = json.loads((Path(tasks.__file__).parent / "examples.json").read_text("utf8"))
SUBMIT = dict(SAMPLES["submit"], resource_id="1", message=" 整理材料\n第 2 页 📚 ")
BINDING = "00000000-0000-4000-8000-000000000001"
TABLES = [
    "conversation",
    "root_task",
    "revision",
    "task",
    "attempt",
    "receipt",
    "event",
    "outbox",
]


def counts(db):
    row = db.execute(
        "SELECT " + ",".join(f"(SELECT count(*) FROM {name})" for name in TABLES)
    ).fetchone()
    return dict(zip(TABLES, row, strict=True))


def validate_examples(emit):
    types = {
        "submit": tasks.Submit,
        "receipt": tasks.Receipt,
        "snapshot": tasks.Snapshot,
        "cancel": tasks.Cancel,
        "stale_cancel": tasks.Cancel,
        "page": tasks.EventPage,
        "reply": tasks.Reply,
        "stale_reply": tasks.Reply,
        "reopen": tasks.Reopen,
        "dispatch": tasks.ExecutionMessage,
        "cancel_message": tasks.ExecutionMessage,
        "task": tasks.StreamEvent,
        "reset": tasks.StreamReset,
    }
    for name, model in types.items():
        model.model_validate_json(json.dumps(SAMPLES[name]))
    assert SAMPLES["stale_cancel"]["revision_no"] != SAMPLES["snapshot"]["revision_no"]
    assert SAMPLES["stale_reply"]["attempt_no"] != SAMPLES["reply"]["attempt_no"]
    invalid = [
        (tasks.Submit, SAMPLES[k])
        for k in ("reply", "reopen", "stale_reply", "stale_cancel")
    ] + [
        (tasks.Submit, {**SAMPLES["submit"], **SAMPLES["reply"]}),
        (tasks.Reply, {**SAMPLES["reply"], "wait_version": 0}),
        (tasks.Reopen, {**SAMPLES["reopen"], "source_revision_no": 0}),
        (tasks.ExecutionMessage, {**SAMPLES["dispatch"], "stop_epoch": "1"}),
        (tasks.ExecutionMessage, {**SAMPLES["dispatch"], "v": 2}),
        (tasks.ExecutionMessage, {**SAMPLES["dispatch"], "v": True}),
        (tasks.StreamEvent, {**SAMPLES["task"], "v": 2}),
        (tasks.StreamReset, {**SAMPLES["reset"], "v": 1.0}),
        (tasks.Receipt, {**SAMPLES["receipt"], "receipt_id": "invalid"}),
    ]
    for model, body in invalid:
        try:
            model.model_validate_json(json.dumps(body))
        except ValidationError:
            continue
        raise AssertionError((model, body))
    emit(
        "contract",
        examples=list(types),
        rejected=len(invalid),
        expected_rejections=13,
        scope="fixed samples only",
    )


class Client:
    def __init__(self, client, role, timings, emit, samples):
        self.client = client
        self.role = role
        self.timings = timings
        self.emit = emit
        self.samples = samples

    def call(
        self,
        case,
        path,
        body=None,
        key=None,
        status=200,
        code=None,
        *,
        headers=None,
        metric=None,
    ):
        headers = dict(headers or {})
        if key is not None:
            headers["Idempotency-Key"] = key
        start = time.perf_counter_ns()
        response = self.client.request(
            "GET" if body is None else "POST", path, json=body, headers=headers
        )
        end = time.perf_counter_ns()
        request_id = response.headers["x-request-id"]
        begin, finish = self.timings.pop(request_id)
        result = response.json() if response.content else None
        server_ms = (finish - begin) / 1e6
        client_ms = (end - start) / 1e6
        self.emit(
            "http",
            test=case,
            actor=self.role,
            path=path,
            key=key,
            body=None if path.startswith("auth/") else body,
            expected=[status, code],
            status=response.status_code,
            result=result,
            request_id=request_id,
            client_ns=[start, end],
            server_ns=[begin, finish],
            server_ms=server_ms,
            client_ms=client_ms,
            metric=metric,
        )
        assert response.status_code == status, (case, response.status_code, result)
        assert (
            response.headers["cache-control"] == "no-store"
            and start <= begin <= finish <= end
        )
        if code:
            assert (
                result["error"]["code"] == code
                and result["error"]["request_id"] == request_id
            ), result
            assert set(result["error"]) == {"code", "message", "request_id"}
        if metric:
            self.samples[metric].append((server_ms, client_ms))
        return result


def interrupt(db, client, emit):
    db.execute("""
        CREATE FUNCTION pause_commit() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(108,1);
            RETURN NEW;
        END $$;
        CREATE CONSTRAINT TRIGGER pause_commit AFTER INSERT ON outbox
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION pause_commit()
    """)
    initial = counts(db)
    with ThreadPoolExecutor(1) as pool:
        for i in range(5):
            with db.transaction():
                db.execute("SELECT pg_advisory_xact_lock(108,1)")
                future = pool.submit(
                    client.call,
                    "X09-08a",
                    "tasks",
                    SUBMIT,
                    "interrupted",
                    503,
                    "unavailable",
                    metric="interrupted",
                )
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    pid = db.execute("""
                        SELECT pid FROM pg_locks WHERE locktype='advisory' AND NOT granted
                        AND pg_backend_pid()=ANY(pg_blocking_pids(pid))
                    """).fetchone()
                    if pid:
                        break
                    if future.done():
                        future.result()
                        raise AssertionError("did not reach commit")
                    time.sleep(0.005)
                assert pid and counts(db) == initial
                assert db.execute(
                    "SELECT pg_terminate_backend(%s,5000)", pid
                ).fetchone() == (True,)
            future.result(timeout=5)
            client.call(
                "X09-08a",
                "task-receipts?command=submit",
                key="interrupted",
                status=404,
                code="not_found",
            )
            after = counts(db)
            emit(
                "rollback",
                trial=i + 1,
                terminated=pid[0],
                phase="outbox deferred commit",
                before=initial,
                after=after,
            )
            assert after == initial
    db.execute("DROP TRIGGER pause_commit ON outbox; DROP FUNCTION pause_commit()")
    return client.call("X09-08a", "tasks", SUBMIT, "interrupted")


def constraints(db, emit):
    outcomes = []
    for statement in (
        "UPDATE revision SET message='changed'",
        "INSERT INTO revision SELECT scope_id,root_id,2,input_hash,'   ' FROM revision",
        "INSERT INTO revision SELECT scope_id,root_id,2,input_hash,repeat('x',32001) FROM revision",
    ):
        try:
            with db.transaction():
                db.execute(statement)
            raise AssertionError("invalid message accepted")
        except psycopg.errors.CheckViolation as exc:
            outcomes.append((statement, exc.sqlstate, exc.diag.constraint_name))
    assert db.execute("SELECT message FROM revision").fetchall() == [
        (SUBMIT["message"],)
    ]
    emit("message_constraints", expected="23514", observed=outcomes)


def flow(db, owner, member, anonymous, receipt, emit):
    root = receipt["root_id"]
    path = "tasks/" + root
    rid = "task-receipts/" + receipt["receipt_id"]
    lookup = "task-receipts?command=submit"
    sid = "interrupted"
    assert counts(db) == dict.fromkeys(TABLES, 1)
    snap = owner.call("X09-08b", path)
    assert snap["message"] == SUBMIT["message"] and snap["state"] == "active"
    assert snap["task"] == {
        "task_id": snap["task"]["task_id"],
        "state": "ready",
        "resource_id": "1",
        "version": 1,
        "binding_ref": BINDING,
        "attempt_no": 1,
    }
    assert (
        int(snap["cursor"]) > 2**53
        and not snap["blocked"]
        and snap["questions"] == snap["verification"] == []
    )
    (cancel,) = snap["allowed_actions"]
    assert cancel == dict(SAMPLES["cancel"], task_id=snap["task"]["task_id"])
    assert (
        owner.call("X09-08b", rid) == owner.call("X09-08b", lookup, key=sid) == receipt
    )
    reordered = dict(reversed(list(SUBMIT.items())), conversation_id=None)
    assert owner.call("X09-08b", "tasks", reordered, sid) == receipt
    for change in (
        {"message": SUBMIT["message"].strip()},
        {"resource_id": "2"},
        {"version": 2},
        {"conversation_id": receipt["conversation_id"]},
    ):
        owner.call(
            "X09-08b", "tasks", {**SUBMIT, **change}, sid, 409, "idempotency_conflict"
        )

    for p, body, key in [
        (path, None, None),
        (path + "/events", None, None),
        (rid, None, None),
        (lookup, None, sid),
        (path + "/cancel", cancel, "untrusted"),
        ("tasks", SUBMIT, "untrusted"),
    ]:
        anonymous.call("X09-08c", p, body, key, 401, "unauthenticated")
        member.call(
            "X09-08c",
            p,
            body,
            key,
            404,
            "not_found",
            headers={"X-Principal-ID": "1", "X-Scope-ID": "1"},
        )
    second = dict(SUBMIT, resource_id="2")
    member.call(
        "X09-08c",
        "tasks",
        dict(second, conversation_id=receipt["conversation_id"]),
        "other",
        404,
        "not_found",
    )
    owner.call("X09-08c", "auth/workspace", {"workspace_id": "2"})
    for p, key in ((path, None), (path + "/events", None), (lookup, sid), (rid, None)):
        owner.call("X09-08c", p, key=key, status=404, code="not_found")
    owner.call("X09-08c", "tasks", SUBMIT, sid, 404, "not_found")
    owner.call("X09-08c", "auth/workspace", {"workspace_id": "1"})

    for change in (
        {"model": "override"},
        {"model_id": "override"},
        {"binding_ref": BINDING},
        {"options": {"model": "override"}},
        {"scope_id": "1"},
        {"principal_id": "1"},
        {"message": "\0"},
        {"message": " \t"},
        {"resource_id": 1},
        {"version": True},
        {"version": 2**31},
        {"resource_id": str(2**63)},
    ):
        owner.call(
            "X10-08a", "tasks", {**SUBMIT, **change}, "invalid", 422, "invalid_input"
        )
    for key in (None, "bad key", "x" * 129):
        owner.call("X10-08a", "tasks", SUBMIT, key, 422, "invalid_input")
    owner.call(
        "X10-08a", "tasks?model=override", SUBMIT, "invalid", 422, "invalid_input"
    )
    owner.call(
        "X10-08a",
        "tasks",
        SUBMIT,
        "unsafe",
        403,
        "unsafe_request",
        headers={"Origin": "https://other.test"},
    )
    owner.call(
        "X10-08a",
        "tasks",
        dict(SUBMIT, resource_id="3"),
        "connection",
        404,
        "not_found",
    )
    owner.call(
        "X10-08a", "tasks", dict(SUBMIT, version=9), "unpublished", 404, "not_found"
    )
    for name in ("reply", "stale_reply", "reopen", "stale_cancel"):
        owner.call("X09-08d", "tasks", SAMPLES[name], "intent", 422, "invalid_input")
    for change in (
        {"revision_no": 2},
        {"attempt_no": 2},
        {"stop_epoch": "1"},
        {"task_id": "9999"},
    ):
        owner.call(
            "X09-08d",
            path + "/cancel",
            {**cancel, **change},
            "stale",
            409,
            "stale_action",
        )
    assert (
        counts(db) == dict.fromkeys(TABLES, 1) and owner.call("X09-08d", path) == snap
    )
    emit("rejections_unchanged", state=counts(db), expected_each=1)

    other = member.call("X09-08c", "tasks", second, sid)
    assert other["root_id"] != root and other["receipt_id"] != receipt["receipt_id"]
    other_path = "tasks/" + other["root_id"]
    owner.call("X09-08c", other_path, status=404, code="not_found")
    assert member.call("X09-08c", lookup, key=sid) == other
    db.execute("UPDATE membership SET enabled=false WHERE scope_id=2")
    member.call("X09-08c", other_path, status=404, code="not_found")
    assert member.call("X09-08c", "auth/me")["workspace_id"] == "3"
    db.execute("UPDATE membership SET enabled=false WHERE scope_id=4")
    member.call("X09-08c", other_path, status=403, code="forbidden")
    db.execute("UPDATE membership SET enabled=true WHERE principal_id=2")
    member.call("X09-08c", "auth/workspace", {"workspace_id": "1"})

    db.execute("""INSERT INTO resource_version VALUES
        (1,1,2,sha256('preset v2'),'00000000-0000-4000-8000-000000000002',NULL)""")
    follow = owner.call(
        "X10-08b",
        "tasks",
        dict(SUBMIT, version=2, conversation_id=receipt["conversation_id"]),
        "v2",
    )
    v2 = owner.call("X10-08b", "tasks/" + follow["root_id"])
    assert (
        v2["task"]["binding_ref"] == BINDING[:-1] + "2"
        and v2["conversation_id"] == receipt["conversation_id"]
    )
    assert owner.call("X10-08b", path) == snap
    db.execute(
        "UPDATE resource_version SET revoked_at=clock_timestamp() WHERE scope_id=1 AND resource_id=1 AND version=1"
    )
    blocked = owner.call("X10-08b", path)
    assert blocked["blocked"]["code"] == "release_revoked" and blocked[
        "allowed_actions"
    ] == [cancel]
    assert (
        blocked["task"] == snap["task"]
        and owner.call("X10-08b", "tasks", SUBMIT, sid) == receipt
    )
    owner.call("X10-08b", "tasks", SUBMIT, "revoked", 409, "release_revoked")
    with patch.dict(os.environ, TASK_ADMISSION_OPEN="0"):
        owner.call(
            "X10-08c",
            "tasks",
            dict(SUBMIT, version=2),
            "closed",
            409,
            "admission_closed",
        )
        assert owner.call("X10-08c", "tasks", SUBMIT, sid) == receipt
        owner.call(
            "X10-08c",
            "tasks",
            dict(SUBMIT, version=2),
            sid,
            409,
            "idempotency_conflict",
        )
        assert (
            owner.call("X10-08c", rid) == receipt
            and owner.call("X10-08c", path) == blocked
        )
        stopped = owner.call("X10-08c", path + "/cancel", cancel, sid)
        assert (
            stopped["command"] == "cancel"
            and stopped["receipt_id"] != receipt["receipt_id"]
        )
        assert owner.call("X10-08c", path + "/cancel", cancel, sid) == stopped
        assert owner.call("X10-08c", "task-receipts?command=cancel", key=sid) == stopped
        owner.call(
            "X10-08c",
            path + "/cancel",
            dict(cancel, attempt_no=2),
            sid,
            409,
            "idempotency_conflict",
        )
        owner.call("X10-08c", path + "/cancel", cancel, "new", 409, "stale_action")
    closed = owner.call("X09-08e", path)
    assert (
        closed["state"] == closed["task"]["state"] == "cancelled"
        and closed["stop_epoch"] == "1"
    )
    assert (
        not closed["allowed_actions"]
        and owner.call("X09-08e", "tasks/" + follow["root_id"]) == v2
    )
    first = owner.call("X09-08e", path + "/events?limit=1")
    assert (
        first["has_more"]
        and first["cursor"] == snap["cursor"]
        and first["watermark"] == closed["cursor"]
    )
    assert [e["kind"] for e in first["events"]] == ["task.submitted"]
    tail = owner.call("X09-08e", path + "/events?after=" + snap["cursor"])
    assert not tail["has_more"] and tail["cursor"] == closed["cursor"]
    assert [e["kind"] for e in tail["events"]] == ["task.cancelled"]
    assert int(tail["cursor"]) > int(first["cursor"]) + 1
    empty = owner.call("X09-08e", path + "/events?after=" + tail["cursor"])
    assert (
        not empty["events"]
        and empty["cursor"] == empty["watermark"] == closed["cursor"]
    )
    for value in (v2["cursor"], str(int(tail["cursor"]) + 1)):
        owner.call(
            "X09-08e",
            path + "/events?after=" + value,
            status=409,
            code="cursor_invalid",
        )
    for param in (
        "limit=101",
        "after=01",
        "after=9223372036854775808",
        "after=0&after=0",
    ):
        owner.call(
            "X09-08e", path + "/events?" + param, status=422, code="invalid_input"
        )
    actions = db.execute(
        """
        SELECT action,action_version,kind,consumed_at IS NOT NULL FROM outbox
        JOIN event USING(scope_id,task_id,attempt_no,event_id)
        WHERE task_id=%s ORDER BY event_id
    """,
        (int(cancel["task_id"]),),
    ).fetchall()
    assert actions == [
        ("dispatch", "v1:1:0", "task.submitted", True),
        ("cancel", "v1:1:1", "task.cancelled", False),
    ]
    wire = []
    for event, (action, version, kind, _) in zip(
        first["events"] + tail["events"], actions, strict=True
    ):
        assert event["kind"] == kind
        message = tasks.ExecutionMessage.model_validate_json(
            json.dumps(
                {
                    "v": 1,
                    "scope_id": "1",
                    "root_id": root,
                    "action": action,
                    "action_version": version,
                    "revision_no": snap["revision_no"],
                    "stop_epoch": (snap if action == "dispatch" else closed)[
                        "stop_epoch"
                    ],
                    "event_id": event["event_id"],
                    "attempt_no": event["attempt_no"],
                    "task_id": event["task_id"],
                    "resource_id": snap["task"]["resource_id"],
                    "version": snap["task"]["version"],
                    "binding_ref": snap["task"]["binding_ref"],
                }
            )
        )
        wire.append(message.model_dump(mode="json"))
    emit(
        "cancel_ledger",
        root=root,
        actions=actions,
        message_samples=wire,
        counts=counts(db),
    )
    deletion(db, owner, member, other, second, sid, emit)


def deletion(db, owner, member, other, second, sid, emit):
    path = "tasks/" + other["root_id"]
    snap = member.call("X09-08f", path)
    cancel = snap["allowed_actions"][0]
    stopped = member.call("X09-08f", path + "/cancel", cancel, "stop")
    before = counts(db)
    db.execute(
        "DELETE FROM conversation WHERE scope_id=2 AND conversation_id=%s",
        (int(other["conversation_id"]),),
    )
    sealed = db.execute(
        "SELECT command,input_hash,receipt_id,root_id FROM receipt WHERE scope_id=2 ORDER BY command"
    ).fetchall()
    assert sealed == [("cancel", None, None, None), ("submit", None, None, None)]
    after = counts(db)
    assert {k: before[k] - after[k] for k in before} == dict(
        dict.fromkeys(TABLES, 1), receipt=0, event=2, outbox=2
    )
    for p, key in (
        (path, None),
        (path + "/events", None),
        ("task-receipts/" + other["receipt_id"], None),
        ("task-receipts/" + stopped["receipt_id"], None),
        ("task-receipts?command=submit", sid),
        ("task-receipts?command=cancel", "stop"),
    ):
        member.call("X09-08f", p, key=key, status=404, code="not_found")
    member.call("X09-08f", path + "/cancel", cancel, "stop", 404, "not_found")
    member.call("X09-08f", "tasks", second, sid, 404, "not_found")
    member.call(
        "X09-08f", "tasks", dict(second, message="其他内容"), sid, 404, "not_found"
    )
    member.call(
        "X09-08f",
        "tasks",
        dict(second, conversation_id=other["conversation_id"]),
        "fresh",
        404,
        "not_found",
    )
    with patch.dict(os.environ, TASK_ADMISSION_OPEN="0"):
        member.call("X09-08f", "tasks", second, sid, 404, "not_found")
    assert counts(db) == after
    assert (
        owner.call("X09-08f", "task-receipts?command=submit", key=sid)["root_id"]
        != other["root_id"]
    )
    emit("sealed", rows=sealed, before=before, after=after, after_replays=counts(db))


def verify(db, url, timings, accounts, emit):
    validate_examples(emit)
    samples = defaultdict(list)
    with ExitStack() as stack:

        def connect(name):
            client = stack.enter_context(
                httpx.Client(
                    base_url=url,
                    trust_env=False,
                    timeout=15,
                    headers={"X-Requested-With": "aet-web"},
                )
            )
            actor = Client(client, name, timings, emit, samples)
            if name != "anonymous":
                me = actor.call("login", "auth/login", accounts[name])
                assert me["workspace_id"] == "1" and me["is_owner"] == (name == "owner")
            return actor

        owner, member, anonymous = map(connect, ("owner", "member", "anonymous"))
        receipt = interrupt(db, owner, emit)
        constraints(db, emit)
        flow(db, owner, member, anonymous, receipt, emit)
        actors = [owner] + [connect("owner") for _ in range(5)]
        measure(db, actors, member, samples, emit)


def ledger(db, key, before, receipt, emit):
    rows = db.execute(
        """
        SELECT r.root_id,p.receipt_id,t.task_id,t.attempt_no,t.version,v.binding_ref,
               e.kind,e.event_id,o.action,o.action_version,o.consumed_at IS NULL,
               rev.input_hash=p.input_hash,rev.message
        FROM receipt p JOIN root_task r USING(scope_id,root_id)
        JOIN revision rev USING(scope_id,root_id,revision_no)
        JOIN task t USING(scope_id,root_id,revision_no)
        JOIN resource_version v USING(scope_id,resource_id,version)
        JOIN attempt USING(scope_id,task_id,attempt_no)
        JOIN event e USING(scope_id,task_id,attempt_no)
        JOIN outbox o USING(scope_id,task_id,attempt_no,event_id)
        WHERE p.scope_id=1 AND command='submit' AND key_hash=%s
    """,
        (hashlib.sha256(key.encode()).digest(),),
    ).fetchall()
    after = counts(db)
    delta = {k: after[k] - before[k] for k in TABLES}
    emit(
        "ledger",
        key=key,
        delta=delta,
        roots=len({row[0] for row in rows}),
        first_dispatches=sum(row[8] == "dispatch" for row in rows),
        rows=rows,
        expected_per_table=1,
    )
    assert delta == dict.fromkeys(TABLES, 1)
    (row,) = rows
    assert str(row[0]) == receipt["root_id"] and str(row[1]) == receipt["receipt_id"]
    assert row[3:5] == (1, 2) and str(row[5]) == BINDING[:-1] + "2"
    assert row[6] == "task.submitted" and row[8:] == (
        "dispatch",
        "v1:1:0",
        True,
        True,
        SUBMIT["message"],
    )


def overlap(db, actors, body, emit):
    key = "contended"
    before = counts(db)
    db.execute("""
        CREATE FUNCTION pause_first() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN PERFORM pg_advisory_xact_lock(108,2); RETURN NEW; END $$;
        CREATE CONSTRAINT TRIGGER pause_first AFTER INSERT ON outbox
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION pause_first()
    """)
    with ThreadPoolExecutor(3) as pool:
        with db.transaction():
            db.execute("SELECT pg_advisory_xact_lock(108,2)")
            first = pool.submit(actors[0].call, "X10-08d", "tasks", body, key)
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                blocked = db.execute("""
                    SELECT pid FROM pg_locks WHERE NOT granted AND locktype='advisory'
                       AND pg_backend_pid()=ANY(pg_blocking_pids(pid))
                """).fetchone()
                if blocked:
                    break
                time.sleep(0.005)
            assert blocked and counts(db) == before
            second = pool.submit(actors[1].call, "X10-08d", "tasks", body, key)
            changed = pool.submit(
                actors[2].call,
                "X10-08d",
                "tasks",
                dict(body, message="changed"),
                key,
                409,
                "idempotency_conflict",
            )
            while time.monotonic() < deadline:
                waiters = db.execute(
                    """
                    WITH RECURSIVE blocked AS (
                        SELECT pid, pg_blocking_pids(pid) AS blockers
                        FROM (SELECT DISTINCT pid FROM pg_locks WHERE NOT granted) pending
                    ), waiters(pid) AS (
                        SELECT pid FROM blocked WHERE %s=ANY(blockers)
                        UNION
                        SELECT b.pid FROM blocked b JOIN waiters w ON w.pid=ANY(b.blockers)
                    )
                    SELECT pid, blockers FROM waiters JOIN blocked USING (pid)
                """,
                    blocked,
                ).fetchall()
                if len(waiters) == 2:
                    break
                time.sleep(0.005)
            assert len(waiters) == 2
            emit("overlap", winner=blocked[0], waiters=waiters, uncommitted=counts(db))
        receipt = first.result()
        assert second.result() == receipt
        changed.result()
    db.execute("DROP TRIGGER pause_first ON outbox; DROP FUNCTION pause_first()")
    ledger(db, key, before, receipt, emit)
    return receipt


def parallel(actors, path, body, key, metric):
    gate = threading.Barrier(len(actors), timeout=8)

    def call(actor):
        gate.wait()
        return actor.call("X10-08e", path, body, key, metric=metric)

    with ThreadPoolExecutor(len(actors)) as pool:
        responses = list(pool.map(call, actors))
    assert all(r == responses[0] for r in responses)
    return responses[0]


def measure(db, actors, member, samples, emit):
    owner = actors[0]
    body = dict(SUBMIT, version=2)
    contended = overlap(db, actors, body, emit)
    path = "tasks/" + contended["root_id"]
    task = owner.call("X10-08d", path)["task"]["task_id"]
    db.execute(
        """UPDATE task SET state='running',holder='fixture',lease_epoch=1
                  WHERE task_id=%s""",
        (int(task),),
    )
    action = owner.call("X10-08d", path)["allowed_actions"][0]
    before = counts(db)
    parallel(actors, path + "/cancel", action, "stop-running", "cancel_race")
    delta = {k: v - before[k] for k, v in counts(db).items()}
    state = db.execute(
        """
        SELECT r.state,r.stop_epoch,t.state,t.holder,t.due,t.claimed_at,t.lease_epoch
        FROM task t JOIN root_task r USING(scope_id,root_id) WHERE task_id=%s
    """,
        (int(task),),
    ).fetchone()
    emit("concurrent_cancel", delta=delta, state=state)
    assert state == ("cancelled", 1, "cancelled", None, None, None, 1)
    assert delta == dict(dict.fromkeys(TABLES, 0), receipt=1, event=1, outbox=1)

    real_connect = api.connect
    connect_ms = []

    def timed_connect(setting="DATABASE_URL"):
        start = time.perf_counter_ns()
        conn = real_connect(setting)
        connect_ms.append((setting, (time.perf_counter_ns() - start) / 1e6))
        return conn

    with patch.object(api, "connect", timed_connect):
        for i in range(5):
            connect_ms.clear()
            owner.call("connection_probe", "tasks", body, f"probe-{i}", metric="probe")
            assert len(connect_ms) == 2
            emit("probe", connections_ms=connect_ms, server_ms=samples["probe"][-1][0])

    for i in range(5):
        key = f"single-{i}"
        before = counts(db)
        receipt = owner.call("X10-08e", "tasks", body, key, metric="submit")
        assert owner.call("X10-08e", "tasks", body, key, metric="replay") == receipt
        assert (
            owner.call(
                "X10-08e", "task-receipts?command=submit", key=key, metric="lookup"
            )
            == receipt
        )
        assert (
            owner.call(
                "X10-08e", "task-receipts/" + receipt["receipt_id"], metric="by_id"
            )
            == receipt
        )
        owner.call(
            "X10-08e",
            "tasks",
            dict(body, message="changed"),
            key,
            409,
            "idempotency_conflict",
            metric="conflict",
        )
        owner.call(
            "X10-08e",
            "tasks",
            dict(body, model="override"),
            key,
            422,
            "invalid_input",
            metric="model",
        )
        path = "tasks/" + receipt["root_id"]
        member.call(
            "X10-08e", path, status=404, code="not_found", metric="unauthorized"
        )
        snap = owner.call("X10-08e", path, metric="snapshot")
        page = owner.call("X10-08e", path + "/events", metric="events")
        assert page["cursor"] == snap["cursor"] and [
            e["kind"] for e in page["events"]
        ] == ["task.submitted"]
        ledger(db, key, before, receipt, emit)
        stopped = owner.call(
            "X10-08e",
            path + "/cancel",
            snap["allowed_actions"][0],
            key,
            metric="cancel",
        )
        assert (
            stopped["command"] == "cancel" and stopped["root_id"] == receipt["root_id"]
        )
        assert owner.call("X10-08e", path)["state"] == "cancelled"

        key = f"parallel-{i}"
        before = counts(db)
        receipt = parallel(actors, "tasks", body, key, "parallel")
        ledger(db, key, before, receipt, emit)

    assert db.execute("SELECT count(*) FROM operation").fetchone() == (0,)
    emit(
        "performance",
        trials=5,
        parallel=len(actors),
        final_counts=counts(db),
        external_operations=0,
    )
    for name, pairs in samples.items():
        assert len(pairs) == {"parallel": 30, "cancel_race": 6}.get(name, 5)

        def stats(values):
            return [min(values), statistics.median(values), max(values)]

        server, client = zip(*pairs, strict=True)
        emit(
            "summary",
            metric=name,
            n=len(pairs),
            server_min_median_max_ms=stats(server),
            client_min_median_max_ms=stats(client),
        )
