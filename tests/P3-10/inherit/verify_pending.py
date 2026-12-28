"""Check the old operation against a non-idempotent HTTP peer after reopening."""

import json
import runpy
import sys
from contextlib import closing
from http.client import HTTPConnection, RemoteDisconnected
from importlib.util import module_from_spec, spec_from_file_location
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

import pytest
from reopen import feedback, prepare
from scenario07 import drive, emit, members
from scenario10 import TESTS, assign, failed, finish, lab, request, rows, write

from app import operations
from app.storage import Scope, scoped

spec = spec_from_file_location("ledger_peer", TESTS / "P1-05/peer.py")
peer = sys.modules[spec.name] = module_from_spec(spec)
spec.loader.exec_module(peer)
pending = runpy.run_path(str(TESTS / "P1-23/server/fixtures.py"))["pending"]


def recorded_failure(state):
    db = state.admin
    original = lab.original_chat
    references = []

    def record(handler, generation, text, call, stream):
        if call and call["name"] == "calculate":
            root, task, *member = db.execute(
                """SELECT t.root_id,t.task_id,m.scope_id,m.org_id,m.workspace_id,m.principal_id
                   FROM task t JOIN membership m USING(scope_id) WHERE t.state='running'"""
            ).fetchone()
            scope = Scope(*member)
            with scoped(db, scope):
                references.append((scope, pending(db, root, task_id=task)))
        return original(handler, generation, text, call, stream)

    with patch.object(lab, "original_chat", record):
        root = failed(state)
    task = rows(state, root)[-1][0]
    ((scope, ref),) = references
    (oid,) = db.execute(
        "SELECT operation_id FROM operation WHERE task_id=%s", (task,)
    ).fetchone()
    operation = operations.read(db, scope, oid).operation
    assert ref == str(operation.binding.query_ref)
    return root, operation


def exercise(state):
    db = state.admin
    root, original = recorded_failure(state)
    oid = str(original.operation_id)
    with peer.service({oid: "drop"}) as remote:
        path = f"/lookup/ops/{oid}"
        body = json.dumps({"business_id": str(original.business_key), "units": 7})
        with closing(HTTPConnection("127.0.0.1", remote.port, timeout=10)) as conn:
            conn.request("POST", path, body)
            with pytest.raises(RemoteDisconnected):
                conn.getresponse()
        assert len(remote.audit()["postings"]) == 1
        finish(state, root)
        route, payload = prepare(state, root)
        new = write(state.user, route, payload)["root_id"]
        assert request(state.user, f"tasks/{new}/goal")["pending"] == 1
        assert (
            request(state.user, f"tasks/{root}")["verification"][0]["operation_id"]
            == oid
        )
        assign(state, new, "甲")
        assert "原操作号" in feedback(state, new)
        import psycopg

        with pytest.raises(
            psycopg.errors.CheckViolation, match="verify previous operation"
        ):
            pending(db, int(new), task_id=rows(state, new)[0][0])
        drive(state, new, {"action": "partial"}, epoch=2)
        result = request(state.user, f"tasks/{new}")
        assert result["partial"] and any(
            g["key"] == "写入" for g in result["unmet_requirements"]
        )
        assert db.execute("SELECT count(*) FROM intent").fetchone() == (1,)

        def lookup(op):
            assert op == original
            with closing(HTTPConnection("127.0.0.1", remote.port, timeout=10)) as conn:
                conn.request("GET", f"/lookup/ops/{op.operation_id}")
                response = conn.getresponse()
                assert response.status == 200
                data = json.loads(response.read())
            assert (data["op_id"], data["business_id"], data["units"]) == (
                oid,
                str(op.business_key),
                7,
            )
            return operations.Evidence(
                op, "succeeded", uuid5(NAMESPACE_URL, data["receipt_id"])
            )

        for _ in range(2):
            assert operations.verify(db, original, lookup).observation == "succeeded"
        audit = remote.audit()
        assert [(r["method"], r["op_id"], r["status"]) for r in audit["requests"]] == [
            ("POST", oid, "disconnect"),
            ("GET", oid, 200),
        ]
        assert len(audit["postings"]) == 1
        assert request(state.user, f"tasks/{new}/goal")["pending"] == 0
        assert request(state.user, f"tasks/{root}")["state"] == "partial"
        assert len(rows(state, new)) == 1
        emit(
            "pending",
            old_writes=1,
            new_intents=0,
            new_submissions=0,
            verification_attempts=2,
            original_queries=1,
            postings=1,
            new_children=0,
            pending_after=0,
        )


if __name__ == "__main__":
    with members() as state:
        exercise(state)
    emit("PASS")
