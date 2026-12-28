"""G02. Exercise process death and late receipts against a non-deduplicating HTTP peer."""

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from http.client import HTTPConnection
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from psycopg import sql

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tests/P1-12"))
import lab
import writes
from lab import emit, scheduler
from peer import service

from app import operations as ledger
from app.checkpoints import Checkpoints
from app.gateway import Turn
from app.operations.reconcile import status
from app.runner import recovery
from app.storage import scoped
from app.tasks import commands, queries


def provision(owner):
    lab.install(owner)
    os.environ["TEST_P112_aet_tasks"] = password = uuid4().hex
    owner.execute(
        sql.SQL("CREATE ROLE aet_tasks LOGIN PASSWORD {}").format(sql.Literal(password))
    )
    owner.execute((ROOT / "db/task_grants.sql").read_text("utf8"))


def begin(db, ticket):
    cp = Checkpoints(db, ticket.holder, ticket, None)
    assert cp.begin(1, sha256(b"controlled G02 request").digest())


def interrupted(owner, db, *, queryable):
    ticket = lab.task_ticket(owner)
    begin(db, ticket)
    op, body = writes.intent(owner, db, ticket, queryable)
    return ticket, op, body


def takeover(owner, db, op):
    ticket = writes.retry(owner, op.task_id)
    begin(db, ticket)
    record = ledger.prepare(db, ticket.holder, ticket, op.business_key, 1)
    assert record.operation == op and ticket.offer.message.attempt_no == 2
    return ticket


def unresolved_cases(owner, db, tasks):
    for phase, queryable in (("after", False), ("lost", False), ("after", True)):
        ticket, op, payload = interrupted(owner, db, queryable=queryable)
        oid = op.operation_id
        root = int(ticket.offer.message.root_id)
        with service({str(oid): "drop"}) as peer:
            writes.kill_at(phase, ticket, op, payload, peer.port)
            with scoped(tasks, writes.SCOPE):
                item = status(tasks, 1, root, oid)
                assert (
                    item.observation == "sending"
                    and item.marked_at
                    and item.observed_at is None
                )
                assert "是否发出未知" in item.notice
            with scheduler() as restarted:
                current = takeover(owner, restarted, op)
                turn = Turn(restarted, current.holder, current, None)
                for _ in range(2):
                    try:
                        recovery.restore(
                            turn,
                            None,
                            None,
                            None,
                            None,
                            lambda original: writes.wire(peer.port, original),
                        )
                    except recovery.UnknownOperation:
                        pass
                    else:
                        raise AssertionError("unknown write allowed generation")
                assert (
                    writes.sender(
                        restarted, current, op, payload, peer.port
                    ).observation
                    == "unknown"
                )
            with scoped(tasks, writes.SCOPE):
                stopped = status(tasks, 1, root, oid, stop=True)
                assert (
                    stopped.tracking == "stopped" and stopped.observation == "unknown"
                )
                assert stopped.channel == ("original" if queryable else "none")

            def unexpected(_):
                raise AssertionError("stopped query")

            assert ledger.verify(db, op, unexpected).observation == "unknown"
            audit = peer.audit()
            requests = [(r["method"], r["status"]) for r in audit["requests"]]
            expected = (
                [("GET", 404)] * 2
                if queryable
                else ([("POST", "disconnect")] if phase == "lost" else [])
            )
            assert requests == expected
            assert len(audit["postings"]) == int(phase == "lost")
            emit(
                "G02-01",
                phase=phase,
                queryable=queryable,
                operation=oid,
                state=stopped.observation,
                tracking=stopped.tracking,
                attempt=current.offer.message.attempt_no,
                requests=requests,
                posted=len(audit["postings"]),
                second_send=False,
            )


def read_receipt(port, original):
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request(
            "GET",
            f"/lookup/ops/{original.operation_id}",
            headers={"X-Request-Id": uuid4().hex},
        )
        response = conn.getresponse()
        data = json.loads(response.read())
    if response.status != 200 or data.get("op_id") != str(original.operation_id):
        return ledger.Evidence(original, "unknown")
    ref = uuid5(NAMESPACE_URL, f"{port}/{data['receipt_id']}")
    return ledger.Evidence(original, "succeeded", ref)


def erase_race(owner, db, tasks):
    ticket, first, body = interrupted(owner, db, queryable=True)
    one = first.operation_id
    root = int(ticket.offer.message.root_id)
    cid = owner.execute(
        "SELECT conversation_id FROM root_task WHERE root_id=%s", (root,)
    ).fetchone()[0]
    # The fresh, isolated identity sequence advances once per issued intent.
    with (
        service({str(one): "drop", str(one + 1): "late"}) as peer,
        ThreadPoolExecutor(1) as writer,
    ):
        writes.kill_at("lost", ticket, first, body, peer.port)
        with scheduler() as restarted:
            current = takeover(owner, restarted, first)
            with scoped(tasks, writes.SCOPE):
                preview = queries.conversation(tasks, 1, cid)
                assert preview.pending_count == 1
                assert preview.verification_ids == [str(first.binding.query_ref)]
            second, payload = writes.intent(owner, restarted, current)
            two = second.operation_id
            assert two == one + 1

            def submit():
                with scheduler() as other, scheduler("aet_verifier") as verifier:
                    return ledger.send(
                        other,
                        current.holder,
                        current,
                        second,
                        1,
                        payload,
                        lambda op, request: writes.wire(peer.port, op, request),
                        verifier=verifier,
                    )

            job = writer.submit(submit)
            try:
                assert peer.posted.wait(10)
                with scoped(tasks, writes.SCOPE):
                    commands.delete_conversation(tasks, 1, cid)
                cursor = owner.execute(
                    "SELECT * FROM verification WHERE operation_id IN (%s,%s)",
                    (one, two),
                )
                fields = [field.name for field in cursor.description]
                assert fields == [
                    "operation_id",
                    "scope_id",
                    "connection_id",
                    "connection_version",
                    "remote_identity_version",
                    "credential_version",
                    "queryable",
                    "query_ref",
                    "observation",
                    "marked_at",
                    "observed_at",
                ]
                assert len(cursor.fetchall()) == 2
                writes.denied(lambda: ledger.read(db, writes.SCOPE, one))
                assert not owner.execute(
                    "SELECT 1 FROM root_task WHERE root_id=%s", (root,)
                ).fetchone()
                with scheduler("aet_verifier") as verifier:
                    original = ledger.unresolved(verifier, one)
                    wrong = replace(
                        original,
                        binding=replace(original.binding, credential_version=uuid4()),
                    )
                    writes.denied(
                        lambda: ledger.verify_deleted(
                            verifier,
                            one,
                            lambda _: ledger.Evidence(wrong, "succeeded", uuid4()),
                        )
                    )
                    assert not ledger.verify_deleted(
                        verifier, one, lambda op: ledger.Evidence(op, "accepted")
                    )
                    assert ledger.verify_deleted(
                        verifier, one, lambda op: read_receipt(peer.port, op)
                    )
                    assert not ledger.verify_deleted(
                        verifier, one, lambda op: read_receipt(peer.port, op)
                    )
                    assert ledger.unresolved(verifier, two)
            finally:
                peer.release.set()
            assert job.result(timeout=8) is None
        audit = peer.audit()
        assert [p["op_id"] for p in audit["postings"]] == [str(one), str(two)]
        assert [r["method"] for r in audit["requests"]] == ["POST", "POST", "GET"]
        assert not owner.execute(
            "SELECT 1 FROM verification WHERE operation_id IN (%s,%s)", (one, two)
        ).fetchone()
        assert not owner.execute(
            "SELECT 1 FROM task WHERE root_id=%s", (root,)
        ).fetchone()
        assert not owner.execute("SELECT 1 FROM model_call").fetchone()
        for table in ("intent", "operation", "event", "outbox", "checkpoint"):
            assert not owner.execute(
                sql.SQL("SELECT 1 FROM {} WHERE task_id=%s").format(
                    sql.Identifier(table)
                ),
                (first.task_id,),
            ).fetchone()
        emit(
            "G02-02",
            preview=preview.pending_count,
            retained=[2, 1, 0],
            fields=fields,
            postings=len(audit["postings"]),
            model_requests=0,
            repeated=0,
            callback_recreated=False,
            rejected_wrong_identity=True,
        )


if __name__ == "__main__":
    with lab.cluster(False), lab.db() as owner:
        provision(owner)
        with scheduler() as db, scheduler("aet_tasks") as tasks:
            unresolved_cases(owner, db, tasks)
            erase_race(owner, db, tasks)
    emit("PASS", shutdown=True)
