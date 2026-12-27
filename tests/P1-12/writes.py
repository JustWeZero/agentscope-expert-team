"""A non-deduplicating, independent P1-05 peer. Authenticate via this test's loopback fixture only."""

import json
import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from http.client import HTTPConnection
from time import perf_counter_ns
from uuid import NAMESPACE_URL, uuid4, uuid5

import psycopg
from lab import claim, dispatch, emit, scheduler, task_ticket
from peer import service

from app import operations as ledger
from app.checkpoints import Checkpoints
from app.storage import Scope

SCOPE = Scope(1, 1, 1, 1)


def denied(fn, error=PermissionError):
    try:
        fn()
    except error:
        return
    raise AssertionError("expected denial")


def wire(port, op, body=None):
    mode = "lookup" if op.binding.query_ref else "blind"
    c = HTTPConnection("127.0.0.1", port, timeout=10)
    request_id = uuid4().hex
    try:
        c.request(
            "POST" if body else "GET",
            f"/{mode}/ops/{op.operation_id}",
            body,
            headers={"X-Request-Id": request_id},
        )
        res = c.getresponse()
        data = json.loads(res.read())
    finally:
        c.close()
    if data.get("op_id") != str(op.operation_id):
        return ledger.Evidence(op, "unknown")
    if res.status == 202:
        return ledger.Evidence(op, "accepted")
    if (
        res.status == (201 if body else 200)
        and data["business_id"] == str(op.business_key)
        and data["units"] == 7
        and data["receipt_id"]
    ):
        return ledger.Evidence(
            op, "succeeded", uuid5(NAMESPACE_URL, f"{port}/{data['receipt_id']}")
        )
    return ledger.Evidence(op, "unknown")


def sender(conn, ticket, op, body, port, step=1):
    return ledger.send(
        conn, ticket.holder, ticket, op, step, body, lambda x, y: wire(port, x, y)
    )


def crash(pipe, when, ticket, op, body, port):
    def pause(phase):
        pipe.send(phase)
        pipe.recv()

    with scheduler() as conn:
        execute = conn.execute

        def hook(sql, *args, **kwargs):
            result = execute(sql, *args, **kwargs)
            if "SET observation='sending'" in sql and when == "before":
                pause("before")
            return result

        def submit(x, y):
            if when == "after":
                pause("after")
            try:
                return wire(port, x, y)
            except OSError:
                pause("lost")

        conn.execute = hook
        ledger.send(conn, ticket.holder, ticket, op, 1, body, submit)


def kill_at(when, ticket, op, body, port):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=crash, args=(child, when, ticket, op, body, port))
    process.start()
    child.close()
    try:
        assert parent.poll(20) and parent.recv() == when
    finally:
        process.kill()
        process.join(10)
        parent.close()
    assert process.exitcode
    emit(
        "G02-kill",
        stage=when,
        pid=process.pid,
        exit=process.exitcode,
        operation=op.operation_id,
    )


def retry(control, task):
    with control.transaction():
        control.execute(
            "UPDATE task SET state='failed',holder=NULL,claimed_at=NULL,due=NULL WHERE task_id=%s",
            (task,),
        )
        control.execute(
            "INSERT INTO attempt(scope_id,task_id,attempt_no) VALUES(1,%s,2)", (task,)
        )
        control.execute(
            "UPDATE task SET state='ready',attempt_no=2 WHERE task_id=%s", (task,)
        )
        dispatch(control, task, 1, 2)
    return claim(control, task)


def intent(control, conn, ticket, queryable=True, step=1):
    task = int(ticket.offer.message.task_id)
    key = uuid4()
    request = json.dumps({"business_id": str(key), "units": 7}).encode()
    binding = ledger.Binding(3, 1, uuid4(), uuid4(), uuid4() if queryable else None)
    with scheduler("aet_acceptor") as issuer:
        op = ledger.issue(issuer, SCOPE, task, key, request, binding)
    assert ledger.prepare(conn, ticket.holder, ticket, key, step).operation == op
    return op, request


def writes(control, conn):
    phases = (
        "before",
        "after",
        "lost",
        "accepted",
        "blind",
        "wrong",
        "late",
        "concurrent",
        "cancelled",
        "revoked",
        "deleted",
    )
    scenarios = {}
    profiles = {}
    for phase in phases:
        t = task_ticket(control)
        cp = Checkpoints(conn, t.holder, t, None)
        assert cp.begin(1, sha256(b"first").digest())
        op, body = intent(control, conn, t, phase != "blind")
        scenarios[phase] = (t, op, body)
        profiles[str(op.operation_id)] = {
            "lost": "drop",
            "blind": "drop",
            "deleted": "drop",
            "cancelled": "accepted",
        }.get(phase, phase)
    denied(
        lambda: ledger.issue(conn, SCOPE, op.task_id, uuid4(), body, op.binding),
        psycopg.errors.InsufficientPrivilege,
    )
    denied(lambda: ledger.prepare(conn, t.holder, t, uuid4(), 1))
    with service(profiles) as peer, ThreadPoolExecutor(max_workers=2) as pool:
        emit("G02-peer", pid=peer.pid, port=peer.port)
        for phase, (ticket, op, body) in scenarios.items():
            scenario(peer, pool, control, conn, phase, ticket, op, body)
        audit = peer.audit()
        requests = audit["requests"]
        assert len({r["request_id"] for r in requests}) == len(requests)
        expected_counts = {
            "after": (0, 2),
            "lost": (1, 1),
            "accepted": (1, 1),
            "wrong": (1, 2),
            "late": (1, 1),
            "revoked": (0, 0),
            "deleted": (1, 1),
            "cancelled": (1, 1),
        }
        for phase, (_, op, _) in scenarios.items():
            ids = str(op.operation_id)
            calls = [r["method"] for r in requests if r["op_id"] == ids]
            assert (calls.count("POST"), calls.count("GET")) == expected_counts.get(
                phase, (1, 0)
            ), (phase, calls)
            assert len(
                [
                    r
                    for r in audit["postings"]
                    if r["business_id"] == str(op.business_key)
                ]
            ) == calls.count("POST")
        assert len(audit["postings"]) == len(phases) - 2
        emit("G02-audit", **audit, repeated=0)


def scenario(peer, pool, control, conn, phase, ticket, op, body):
    port = peer.port
    key = op.business_key
    start = perf_counter_ns()

    def send():
        with scheduler() as c:
            return sender(c, ticket, op, body, port)

    def lookup():
        return ledger.verify(conn, op, lambda x: wire(port, x))

    denied(lambda: ledger.read(conn, Scope(2, 1, 1, 2), op.operation_id))
    denied(
        lambda: sender(
            conn,
            ticket,
            replace(op, binding=replace(op.binding, credential_version=uuid4())),
            body,
            port,
        )
    )
    denied(lambda: sender(conn, ticket, op, b"altered", port))
    denied(lambda: sender(conn, ticket, op, bytearray(body), port), TypeError)
    if phase in ("before", "after", "lost"):
        kill_at(phase, ticket, op, body, port)
        initial = control.execute(
            "SELECT observation FROM operation WHERE operation_id=%s",
            (op.operation_id,),
        ).fetchone()[0]
        assert initial == ("prepared" if phase == "before" else "sending")
        assert ledger.read(conn, SCOPE, op.operation_id).observation == initial
        old = ticket
        ticket = retry(control, op.task_id)
        cp = Checkpoints(conn, ticket.holder, ticket, None)
        assert cp.begin(1, sha256(b"new").digest())
        assert ledger.prepare(conn, ticket.holder, ticket, key, 1).operation == op
        denied(lambda: sender(conn, old, op, body, port))
        result = send()
        if phase != "before":
            assert result.observation == "sending"
            result = lookup()
            assert lookup() == result
    elif phase == "late":
        delayed = pool.submit(send)
        try:
            assert peer.posted.wait(10)
            result = lookup()
        finally:
            peer.release.set()
        assert delayed.result() == result
        evidence = ledger.Evidence(op, "succeeded", result.receipt_ref)
        assert ledger.observe(conn, op, evidence) == result
        denied(
            lambda: ledger.observe(conn, op, replace(evidence, receipt_ref=uuid4())),
            ValueError,
        )
        denied(
            lambda: ledger.observe(
                conn,
                op,
                replace(evidence, operation=replace(op, business_key=uuid4())),
            )
        )
    elif phase == "concurrent":
        a, b = pool.submit(send), pool.submit(send)
        records = [a.result(), b.result()]
        assert sum(bool(r.receipt_ref) for r in records) >= 1
        result = send()
    elif phase == "revoked":
        control.execute(
            "UPDATE intent SET revoked_at=clock_timestamp() WHERE operation_id=%s",
            (op.operation_id,),
        )
        denied(send)
        denied(lambda: ledger.prepare(conn, ticket.holder, ticket, key, 1))
        return
    else:
        result = send()
        if phase == "deleted":
            assert result.observation == "unknown"
            control.execute(
                "DELETE FROM conversation WHERE conversation_id=(SELECT conversation_id FROM root_task WHERE root_id=%s)",
                (ticket.offer.message.root_id,),
            )
            denied(send)
            denied(lambda: ledger.prepare(conn, ticket.holder, ticket, key, 1))
            denied(
                lambda: ledger.unresolved(conn, op.operation_id),
                psycopg.errors.InsufficientPrivilege,
            )
            with scheduler("aet_verifier") as verifier:
                retained = ledger.unresolved(verifier, op.operation_id)
                assert retained == ledger.Verification(
                    op.scope.scope_id, op.operation_id, op.binding
                )
                with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as c:
                    c.request(
                        "GET",
                        f"/lookup/ops/{retained.operation_id}",
                        headers={"X-Request-Id": uuid4().hex},
                    )
                    response = c.getresponse()
                    fields = json.loads(response.read())
                    assert (
                        response.status == 200
                        and fields["op_id"] == str(retained.operation_id)
                        and fields["receipt_id"]
                    )
                ref = uuid5(NAMESPACE_URL, f"{port}/{fields['receipt_id']}")
                denied(
                    lambda: ledger.clear_deleted(conn, retained, ref),
                    psycopg.errors.InsufficientPrivilege,
                )
                assert not ledger.clear_deleted(
                    verifier,
                    replace(
                        retained,
                        binding=replace(retained.binding, credential_version=uuid4()),
                    ),
                    ref,
                )
                assert ledger.clear_deleted(verifier, retained, ref)
                assert not ledger.clear_deleted(verifier, retained, ref)
                assert ledger.unresolved(verifier, op.operation_id) is None
            emit("G02-deleted", operation=op.operation_id, recreated=False)
            return
        if phase == "cancelled":
            assert result.observation == "accepted"
            with control.transaction():
                control.execute(
                    "UPDATE root_task SET stop_epoch=stop_epoch+1,state='cancelled' WHERE root_id=%s",
                    (ticket.offer.message.root_id,),
                )
                control.execute(
                    "UPDATE task SET state='cancelled',holder=NULL,due=NULL,claimed_at=NULL WHERE task_id=%s",
                    (op.task_id,),
                )
            denied(send)
            assert lookup().receipt_ref
            result = ledger.stop_tracking(conn, op)
            row = control.execute(
                """SELECT t.state,o.observation,o.tracking,
                (SELECT count(*) FROM event WHERE task_id=t.task_id AND kind IN ('step.completed','task.done'))
                FROM task t JOIN operation o USING(scope_id,task_id) WHERE o.operation_id=%s""",
                (op.operation_id,),
            ).fetchone()
            assert row == ("cancelled", "succeeded", "stopped", 0)
            emit("G02-cancelled", operation=op.operation_id, state=row)
            return
        if phase == "accepted":
            assert result.observation == "accepted" and send() == result
            result = lookup()
        else:
            assert result.observation == "unknown" and lookup() == lookup() == result
    expected = "unknown" if phase in ("after", "blind", "wrong") else "succeeded"
    assert result.observation == expected and send() == result
    stopped = ledger.stop_tracking(conn, op)
    assert (
        stopped.tracking == "stopped"
        and stopped.observation == expected
        and send() == stopped
        and lookup() == stopped
    )
    rows = control.execute(
        """SELECT o.operation_id,o.attempt_no,o.observation,o.receipt_ref,o.tracking,
        t.attempt_no,t.state,o.marked_at,o.observed_at FROM operation o JOIN task t USING(scope_id,task_id)
        WHERE operation_id=%s""",
        (op.operation_id,),
    ).fetchall()
    assert len(rows) == 1 and rows[0][1] == 1 and rows[0][6] == "running"
    emit(
        "G02-trace",
        phase=phase,
        business=key,
        rows=rows,
        elapsed_ns=perf_counter_ns() - start,
    )
