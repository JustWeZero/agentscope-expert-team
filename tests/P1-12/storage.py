"""Object and transaction faults at real service boundaries."""

import asyncio
import copy
import json
import multiprocessing
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg
from lab import claim, client, db, docker, emit, ready, scheduler, task_ticket
from peer import service
from writes import denied, intent, sender

from app import operations
from app.checkpoints import Blocked, Checkpoints, Pending, State, Store
from app.checkpoints.payload import payload
from app.scheduler.queue import read_checkpoint
from contracts.worker import Ticket

HASH = sha256(b"first").digest()


def store(log):
    """Capture provider response status and request IDs, never signed headers or bodies."""
    s = client()

    def start(params, context, **kwargs):
        body = params.get("Body", b"")
        context["audit"] = (
            params.get("Key"),
            len(body.getbuffer()) if hasattr(body, "getbuffer") else len(body),
            time.perf_counter_ns(),
        )

    def end(model, parsed, context, http_response, **kwargs):
        key, size, started = context["audit"]
        meta = parsed["ResponseMetadata"]
        log.append(
            [
                model.name,
                key,
                http_response.status_code,
                meta.get("RequestId"),
                parsed.get("ContentLength", size),
                started,
                time.perf_counter_ns(),
            ]
        )

    s.meta.events.register("before-parameter-build.s3", start)
    s.meta.events.register("after-call.s3", end)
    return Store(s, os.environ["TEST_P112_BUCKET"])


def context(n):
    return State(
        context={"step": n},
        results={"tool": "ok"},
        pending=[Pending(id="call2", name="Lookup", input="{}", source="fixture")],
        watermark=n,
        remaining=42,
        wait_version=n,
    )


def agent_fixture():
    import probe

    with tempfile.TemporaryDirectory() as temp:
        seed = asyncio.run(probe.run("seed", "both", Path(temp), None))
        row = asyncio.run(probe.run("B", "ledger", Path(temp), seed["reply_id"]))
    raw = {
        "agent_state": row["state"],
        "reply_id": seed["reply_id"],
        "context": {"fixture": 1},
        "results": {"B": probe.ANSWERS["B"]},
        "pending": row["ledger"]["pending"],
        "watermark": 1,
        "wait_version": 2,
        "remaining": 30,
        "credential_refs": [uuid4()],
    }
    state = State(**raw)
    denied(lambda: State(**dict(raw, pending=[])), ValueError)
    denied(lambda: State(**dict(raw, pending=[], agent_name="wrong")), ValueError)
    denied(lambda: State(**dict(raw, pending=raw["pending"] * 2)), ValueError)
    invalid = copy.deepcopy(raw)
    invalid["agent_state"]["context"].append(
        copy.deepcopy(invalid["agent_state"]["context"][-1])
    )
    denied(lambda: State(**invalid), ValueError)
    for path in ("/bad", "a/../b", "x\\y", "", "C:/bad", "x//y", "x" * 257):
        denied(lambda path=path: payload({path: b""}, state), ValueError)
    denied(lambda: payload({"a": b"", "a/b": b""}, state), ValueError)
    nested = context(1)
    nested.pending[0].input = json.dumps({"api_key": "fixture"})
    denied(lambda: payload({}, nested), ValueError)
    emit(
        "G06-state",
        reply=state.reply_id,
        pending=[p.id for p in state.pending],
        done=list(state.results),
        calls_before=[p["id"] for p in seed["ledger"]["pending"]],
        rejected=[
            "missing",
            "author",
            "duplicate",
            "reply",
            "paths",
            "nested_credential",
        ],
    )
    return state


def audit(control, ticket, phase):
    task = int(ticket.offer.message.task_id)
    data = control.execute(
        """SELECT c.step_no,c.manifest_key,c.lease_epoch,c.bytes,c.format_version,c.framework_version,c.event_id,
        e.kind,e.lease_epoch,e.occurred_at,b.action,b.action_version,b.consumed_at,(SELECT count(*) FROM object_ref r
        WHERE (r.task_id,r.attempt_no,r.call_path,r.step_no)=(c.task_id,c.attempt_no,c.call_path,c.step_no))
        FROM checkpoint c JOIN event e USING(scope_id,task_id,attempt_no,event_id)
        JOIN outbox b USING(scope_id,task_id,attempt_no,event_id) WHERE c.task_id=%s ORDER BY step_no""",
        (task,),
    ).fetchall()
    counts = control.execute(
        """SELECT (SELECT count(*) FROM event WHERE task_id=%s AND kind='step.completed'),
       (SELECT count(*) FROM outbox WHERE task_id=%s AND action='step.next'),
       (SELECT count(*) FROM checkpoint WHERE task_id=%s)""",
        (task, task, task),
    ).fetchone()
    assert counts == (len(data),) * 3 and all(
        r[2] == r[8] and r[7] == "step.completed" and r[10] == "step.next" and r[-1] > 0
        for r in data
    )
    emit("G06-db", phase=phase, task=task, rows=data, counts=counts)
    return data


def interrupted(pipe, ticket, phase):
    logs = []
    objects = store(logs)

    def hold():
        pipe.send((phase, logs))
        pipe.recv()

    with scheduler() as conn:
        cp = Checkpoints(conn, ticket.holder, ticket, objects)
        if phase == "upload":
            put = objects.put

            def stop(key, body):
                put(key, body)
                hold()

            objects.put = stop
        if phase == "precommit":
            publish = cp._publish

            def before(*args):
                publish(*args)
                hold()

            cp._publish = before
        assert cp.save(2, {"same": b"new", "empty": b""}, context(2))
        hold()


def crash_matrix(control, conn, cp):
    ticket = cp.ticket
    assert cp.begin(2, HASH)
    op, body = intent_for_second(control, conn, ticket)
    with service({}) as peer:
        # Store an actual receipt before losing local save progress.
        result = send_second(conn, ticket, op, body, peer.port)
        assert result.receipt_ref
        for phase in ("upload", "precommit", "postcommit"):
            ctx = multiprocessing.get_context("spawn")
            parent, child = ctx.Pipe()
            proc = ctx.Process(target=interrupted, args=(child, ticket, phase))
            proc.start()
            child.close()
            try:
                assert parent.poll(20)
                actual, logs = parent.recv()
                assert actual == phase
            finally:
                proc.kill()
                proc.join(10)
                parent.close()
            assert proc.exitcode
            expected = 2 if phase == "postcommit" else 1
            emit("G06-kill", stage=phase, pid=proc.pid, exit=proc.exitcode, access=logs)
            assert len(audit(control, ticket, phase)) == expected
            with scheduler() as other:
                restored = Checkpoints(other, ticket.holder, ticket, cp.store).restore()
                assert restored.step == expected
                if expected == 1:
                    assert send_second(other, ticket, op, body, peer.port) == result
        assert cp.begin(3, HASH)
        assert not cp.begin(3, HASH)
        assert cp.restore().files == {"same": b"new", "empty": b""}
        accounting = peer.audit()
        assert len(accounting["requests"]) == len(accounting["postings"]) == 1
        emit(
            "G06-only-save",
            operation=op.operation_id,
            receipt=result.receipt_ref,
            **accounting,
        )


def race(control, conn, objects):
    ticket = task_ticket(control)
    cp = Checkpoints(conn, ticket.holder, ticket, objects)
    assert cp.begin(1, HASH)
    barrier = Barrier(3, timeout=10)
    log = []

    def writer():
        with scheduler() as c:
            backend = store(log)
            put = backend.put

            def pause(key, data):
                put(key, data)
                if key.startswith("manifest/"):
                    barrier.wait()
                    barrier.wait()

            backend.put = pause
            return Checkpoints(c, ticket.holder, ticket, backend).save(
                1, {"a": b"immutable"}, context(1)
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        both = [pool.submit(writer) for _ in range(2)]
        barrier.wait()
        assert not audit(control, ticket, "both-uploaded")
        assert not objects.sweep(conn)
        barrier.wait()
        results = [r.result() for r in both]
    assert sorted(results) == [False, True] and len(audit(control, ticket, "race")) == 1
    emit("G06-race", access=log, results=results)
    assert not cp.save(1, {"a": b"immutable"}, context(1))
    denied(lambda: cp.save(1, {"a": b"changed"}, context(1)), Blocked)
    denied(lambda: cp.begin(1, b"z" * 32), Blocked)
    denied(lambda: cp.begin(3, HASH), Blocked)
    assert not cp.begin(1, HASH)
    return cp


def policy_change(control, conn, cp):
    """Change the required isolation while the final metadata read waits on task."""
    task = int(cp.ticket.offer.message.task_id)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with control.transaction():
            control.execute("SELECT 1 FROM task WHERE task_id=%s FOR UPDATE", (task,))
            read = pool.submit(read_checkpoint, conn, cp.holder, cp.ticket, "root")
            end = time.monotonic() + 5
            while not control.execute(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))",
                (conn.info.backend_pid,),
            ).fetchone()[0]:
                assert time.monotonic() < end
                time.sleep(0.01)
            control.execute("UPDATE queue_policy SET isolation='probe'")
        result = read.exception(timeout=5)
        emit("G06-policy", task=task, blocked=isinstance(result, PermissionError))
        assert isinstance(result, PermissionError)
    control.execute("UPDATE queue_policy SET isolation='sandbox'")
    assert not conn.execute(
        "SELECT nullif(current_setting('app.scope_id',true),'')"
    ).fetchone()[0]


def integrity(control, conn, cp):
    ticket = cp.ticket
    task = int(ticket.offer.message.task_id)
    objects = cp.store
    bucket = objects.bucket
    s = objects.client
    raw_keys = control.execute(
        "SELECT object_key FROM stored_object WHERE task_id=%s UNION ALL SELECT manifest_key FROM checkpoint WHERE task_id=%s",
        (task, task),
    ).fetchall()
    for (key,) in raw_keys:
        orig = s.get_object(Bucket=bucket, Key=key)["Body"].read()
        denied(lambda key=key: objects.put(key, b"replacement"), Blocked)
        assert s.get_object(Bucket=bucket, Key=key)["Body"].read() == orig
        s.put_object(Bucket=bucket, Key=key, Body=b"x" * len(orig))
        denied(cp.restore, Blocked)
        denied(lambda: cp.begin(2, HASH), Blocked)
        s.delete_object(Bucket=bucket, Key=key)
        denied(cp.restore, Blocked)
        denied(lambda: cp.begin(2, HASH), Blocked)
        s.put_object(Bucket=bucket, Key=key, Body=orig)
    for name, broken, valid in (
        ("format_version", 2, 1),
        ("framework_version", "2.0.12", "2.0.13"),
    ):

        def inject(value, name=name):
            with control.transaction():
                control.execute("ALTER TABLE checkpoint DISABLE TRIGGER fixed")
                control.execute(
                    f"UPDATE checkpoint SET {name}=%s WHERE task_id=%s", (value, task)
                )
                control.execute("ALTER TABLE checkpoint ENABLE TRIGGER fixed")

        inject(broken)
        denied(cp.restore, Blocked)
        denied(lambda: cp.begin(2, HASH), Blocked)
        inject(valid)
    other = task_ticket(control, scope=2)
    denied(Checkpoints(conn, other.holder, ticket, objects).restore)
    bad = ticket.model_copy(deep=True)
    bad.offer.message.scope_id = "2"
    denied(Checkpoints(conn, ticket.holder, bad, objects).restore)
    assert Checkpoints(conn, other.holder, other, objects).restore() is None
    policy_change(control, conn, cp)
    assert cp.restore().files == {"a": b"immutable"}
    assert audit(control, ticket, "integrity")[0][12] is None
    emit(
        "G06-integrity",
        keys=raw_keys,
        blocked=[
            "conflicting-put",
            "corrupt",
            "missing",
            "format",
            "framework",
            "holder",
            "scope",
        ],
        consumed=0,
    )


def intent_for_second(control, conn, ticket):
    return intent(control, conn, ticket, step=2)


def send_second(conn, ticket, op, body, port):
    return sender(conn, ticket, op, body, port, step=2)


def stale(control, conn, objects):
    for fault in ("revoked", "expired"):
        _stale(control, conn, objects, fault)


def _stale(control, conn, objects, fault):
    t = task_ticket(control, seconds=1.5 if fault == "expired" else 180)
    task = int(t.offer.message.task_id)
    log = []
    backend = store(log)
    put = backend.put
    cp = Checkpoints(conn, t.holder, t, backend)
    assert cp.begin(1, HASH)

    def pause(key, data):
        put(key, data)
        if key.startswith("manifest/"):
            if fault == "revoked":
                control.execute("UPDATE membership SET enabled=false WHERE scope_id=1")
            else:
                wait = control.execute(
                    "SELECT extract(epoch FROM due-clock_timestamp()) FROM task WHERE task_id=%s",
                    (task,),
                ).fetchone()[0]
                assert wait > 0
                # The Docker Desktop VM and host monotonic clocks may drift.
                deadline = time.monotonic() + 10
                while True:
                    timing = control.execute(
                        "SELECT due,clock_timestamp(),due <= clock_timestamp() FROM task WHERE task_id=%s",
                        (task,),
                    ).fetchone()
                    if timing[2]:
                        emit(
                            "G06-expired", task=task, due=timing[0], observed=timing[1]
                        )
                        break
                    assert time.monotonic() < deadline
                    time.sleep(0.05)

    backend.put = pause
    denied(lambda: cp.save(1, {"file": b"old"}, context(1)))
    assert not audit(control, t, fault)
    denied(cp.restore)
    if fault == "revoked":
        control.execute("UPDATE membership SET enabled=true WHERE scope_id=1")
    else:
        new = claim(control, task)
        assert new.offer.lease_epoch == "2"
        replacement = Checkpoints(conn, new.holder, new, objects)
        assert not replacement.begin(1, HASH)
        assert replacement.save(1, {"file": b"new"}, context(1))
        denied(lambda: cp.save(1, {"file": b"old"}, context(1)))
        denied(lambda: cp.begin(2, HASH))
        assert replacement.begin(2, HASH) and not replacement.begin(2, HASH)
        rows = audit(control, new, "takeover")
        assert len(rows) == 1 and rows[0][2] == 2 and rows[0][12]
    emit("G06-denied", fault=fault, access=log, stale_commits=0, stale_deliveries=0)


def ports(ids):
    os.environ["TEST_PG"] = docker("port", ids[0], "5432").split(":")[-1]
    os.environ["TEST_URL"] = (
        "http://127.0.0.1:" + docker("port", ids[1], "9000").split(":")[-1]
    )
    ready(client().list_buckets)


def disconnected(control, conn, ids, cp):
    ticket = task_ticket(control)
    fresh = Checkpoints(conn, ticket.holder, ticket, cp.store)
    assert fresh.begin(1, HASH)
    op, body = intent(control, conn, ticket)
    with service({}) as peer:
        before = sender(conn, ticket, op, body, peer.port)
        assert before.receipt_ref
        docker("stop", "-t", "3", ids[1])
        try:
            denied(cp.restore, Blocked)
            denied(lambda: cp.begin(2, HASH), Blocked)
            denied(lambda: fresh.save(1, {"reply": b"ok"}, context(1)), Blocked)
            assert not audit(control, ticket, "down")
        finally:
            docker("start", ids[1])
            ports(ids)
        log = []
        fresh.store = store(log)
        assert fresh.save(1, {"reply": b"ok"}, context(1))
        assert fresh.restore().files["reply"] == b"ok"
        denied(lambda: sender(conn, ticket, op, body, peer.port))
        assert operations.read(conn, op.scope, op.operation_id) == before
        accounting = peer.audit()
        assert len(accounting["requests"]) == len(accounting["postings"]) == 1
        emit(
            "G06-service",
            access=log,
            operation=op.operation_id,
            receipt=before.receipt_ref,
            **accounting,
        )
        return ticket


def gc(control, conn, backend, ticket):
    control.execute(
        "UPDATE checkpoint_upload SET expires_at=clock_timestamp()-interval '1 second'"
    )

    def sweep():
        with scheduler() as db_conn:
            return backend.sweep(db_conn)

    with ThreadPoolExecutor(max_workers=3) as pool:
        sweeps = [pool.submit(sweep) for _ in range(2)]
        assert (
            Checkpoints(conn, ticket.holder, ticket, backend).restore().files["reply"]
            == b"ok"
        )
        deleted = set().union(*(r.result() for r in sweeps))
    live = {
        row[0]
        for row in control.execute(
            "SELECT object_key FROM stored_object UNION SELECT manifest_key FROM checkpoint"
        )
    }
    actual = {
        r["Key"]
        for r in backend.client.list_objects_v2(Bucket=backend.bucket)["Contents"]
    }
    assert deleted and not live & deleted and live == actual, (
        live - actual,
        actual - live,
    )
    late = next(iter(deleted))
    backend.put(late, b"late")
    assert not sweep()
    assert control.execute(
        "SELECT deleting_at IS NOT NULL FROM checkpoint_upload WHERE object_key=%s",
        (late,),
    ).fetchone() == (True,)
    control.execute(
        "UPDATE checkpoint_upload SET expires_at=clock_timestamp()-interval '1 second' WHERE object_key=%s",
        (late,),
    )
    assert sweep() == [late]
    emit("X09-gc", deleted=sorted(deleted), late=late, retained=sorted(live), missing=0)


def unresolved(control, conn, backend):
    t = task_ticket(control)
    cp = Checkpoints(conn, t.holder, t, backend)
    assert cp.begin(1, HASH)
    op, body = intent(control, conn, t, False)
    with service({str(op.operation_id): "accepted"}) as peer:
        result = sender(conn, t, op, body, peer.port)
        assert result.observation == "accepted"
        assert operations.verify(conn, op, lambda _: 1 / 0) == result
        denied(lambda: cp.save(1, {}, context(1)), Blocked)
        assert operations.stop_tracking(conn, op).tracking == "stopped"
        denied(lambda: cp.save(1, {}, context(1)), Blocked)
        assert not audit(control, t, "unresolved")
        assert sender(conn, t, op, body, peer.port).tracking == "stopped"
        accounting = peer.audit()
        assert len(accounting["requests"]) == 1
        emit("G02-unresolved", operation=op.operation_id, **accounting)


def expired_upload(control, conn, backend):
    t = task_ticket(control)
    cp = Checkpoints(conn, t.holder, t, backend)
    assert cp.begin(1, HASH)
    publish = cp._publish

    def late(*args):
        control.execute(
            "UPDATE checkpoint_upload SET expires_at=clock_timestamp()-interval '1 second' WHERE object_key=%s",
            (args[3],),
        )
        publish(*args)

    cp._publish = late
    denied(lambda: cp.save(1, {}, context(1)), psycopg.errors.CheckViolation)
    assert not audit(control, t, "upload-expired")


def matrix(control, conn, ids):
    state = agent_fixture()
    access = []
    backend = store(access)
    ticket = task_ticket(control)
    cp = Checkpoints(conn, ticket.holder, ticket, backend)
    assert cp.begin(1, HASH)
    assert cp.save(1, {"same": b"old", "empty": b""}, state)
    restored = cp.restore()
    assert restored.state == state and restored.files["same"] == b"old"
    assert restored.file_version("same").sha256 == sha256(b"old").hexdigest()
    crash_matrix(control, conn, cp)
    raced = race(control, conn, backend)
    integrity(control, conn, raced)
    stale(control, conn, backend)
    unresolved(control, conn, backend)
    expired_upload(control, conn, backend)
    emit("G06-access", access=access)
    ticket = disconnected(control, conn, ids, raced)
    os.environ["TEST_P112_TICKET"] = ticket.model_dump_json()


def restart(ids):
    access = []
    docker("restart", "-t", "5", *ids)
    ports(ids)
    ticket = Ticket.model_validate_json(os.environ.pop("TEST_P112_TICKET"))
    with ready(db) as control, scheduler() as conn:
        backend = store(access)
        cp = Checkpoints(conn, ticket.holder, ticket, backend)
        assert cp.restore().files["reply"] == b"ok"
        assert len(audit(control, ticket, "restarted")) == 1
        gc(control, conn, backend, ticket)
        assert cp.restore().files["reply"] == b"ok"
        assert control.execute(
            "SELECT max(n) FROM (SELECT count(*) n FROM outbox WHERE action='step.next' GROUP BY scope_id,task_id,attempt_no,event_id) grouped"
        ).fetchone() == (1,)
        control.execute("DELETE FROM conversation")
        denied(cp.restore)
        removed = backend.sweep(conn)
        assert removed and not backend.client.list_objects_v2(
            Bucket=backend.bucket
        ).get("Contents")
        assert not backend.client.list_multipart_uploads(Bucket=backend.bucket).get(
            "Uploads"
        )
        assert control.execute("SELECT count(*) FROM checkpoint_upload").fetchone() == (
            0,
        )
        emit(
            "G06-restart",
            access=access,
            removed=removed,
            objects=0,
            multipart=0,
            duplicate_actions=0,
        )
