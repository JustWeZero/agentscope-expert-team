"""Real owner requests, unknown submissions and original-number verification."""

import logging
import os
import subprocess
import sys
from pathlib import Path
from statistics import median
from time import perf_counter_ns
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "docs/verification/p4"), str(ROOT / "tests/P3-07")]
from entries import business, emit, execute, lab, members, publish, release, request, submit, targets, trial, warehouse
from connections import write

REV = {"revision_no": 1}


def send(state, peer, target):
    _, receipt = submit(state.user, target, '{"quantity":3}')
    peer.fault("drop")
    execute(state, receipt, "tool_unknown")
    peer.fault("ok")
    root = receipt["root_id"]
    pending, = request(state.user, "tasks/" + root)["verification"]
    assert pending["observation"] == "unknown"
    op = pending["operation_id"]
    base = f"tasks/{root}/operations/{op}"
    trace = request(state.user, base + "/context")
    assert trace["sources"] == {"quantity": "message"} and trace["subject"] == peer.subject
    assert trace["conversation_id"] == receipt["conversation_id"]
    assert (trace["resource_id"], trace["expert_version"]) == (target["resource_id"], target["version"])
    posted = business(peer)[-1]
    assert posted["arguments"] == {"operation_id": op, "quantity": 3}
    assert posted["posted"] and posted["reply"] == "dropped"
    emit("X40-lost", root=root, operation_id=op, trace=trace, event=posted)
    return base, op, receipt


def verify(state, peer):
    user = state.user
    lab.dual.slot(state.admin)
    ref = publish(user, peer, mode="jobs")
    aid, target = release(user, ref)
    base, op, receipt = send(state, peer, target)
    uri = base + "/verify"
    count = len(peer.events())
    request(state.owner, base + "/context", status=404)
    request(state.owner, uri, REV, 404)
    request(user, uri.replace("tasks/" + receipt["root_id"], "tasks/777"), REV, 404)
    request(user, uri, {"revision_no": 2}, 409)
    request(user, uri, REV | {"operation_id": "other"}, 422)
    assert len(peer.events()) == count
    emit("X40-rejected", other=404, wrong_tree=404, revision=409, injection=422, requests=0)
    for fault in ("mismatch", "unknown", "reject"):
        peer.fault(fault)
        error = request(user, uri, REV, 409)["error"]
        assert error["code"] == "unconfirmed", error
        assert request(user, base)["observation"] == "unknown"
    peer.fault("ok")
    trial_check(state, peer, aid)
    deleted(state, peer, target)
    path = f"agent-connections/{ref['id']}"
    write(user, path + "/versions/1/disable", draft=request(user, path + "/draft"))
    samples = []
    for _ in range(5):
        before = perf_counter_ns()
        accepted = request(user, uri, REV)
        samples.append(round((perf_counter_ns() - before) / 1e6, 3))
        assert accepted["observation"] == "accepted"
    peer.complete(op)
    assert request(user, uri, REV)["observation"] == "succeeded"
    request(user, uri, REV, 409)
    posted, *queries = [e for e in business(peer) if e["arguments"]["operation_id"] == op]
    assert len(queries) == 9
    assert all(e["tool"] == "status" and e["arguments"] == {"operation_id": op} for e in queries)
    assert posted["posted"] and not any(e["posted"] for e in queries)
    emit("X40-verify", status="succeeded", writes=1, queries=len(queries), samples_ms=samples,
         median_ms=median(samples), handling_ns=[e["handling_ns"] for e in queries[-6:-1]], events=queries)


def trial_check(state, peer, aid):
    _, live = trial(state.user, aid, '{"quantity":2}')
    execute(state, live)
    root = live["root_id"]
    op, = state.admin.execute("SELECT operation_id FROM mcp_trace WHERE root_id=%s", (root,)).fetchone()
    uri = f"tasks/{root}/operations/{op}"
    for wrong in (uri, f"trials/999/{uri}"):
        request(state.user, wrong + "/context", status=404)
        request(state.user, wrong + "/verify", REV, 404)
    base = f"trials/{live['id']}/{uri}"
    context = request(state.user, base + "/context")
    assert context["subject"] == peer.subject
    assert request(state.user, base + "/verify", REV)["observation"] == "accepted"
    assert request(state.user, base + "/stop", {})["tracking"] == "stopped"
    request(state.user, base + "/verify", REV, 409)
    emit("X40-trial", op=op, wrong_domain=404, target="accepted", post_stop=409)


def deleted(state, peer, target):
    user = state.user
    db = state.admin
    base, op, receipt = send(state, peer, target)
    assert user.delete("conversations/" + receipt["conversation_id"]).status_code == 204
    request(user, base, status=404)
    request(user, base + "/context", status=404)
    request(user, base + "/verify", REV, 404)
    record = db.execute("SELECT * FROM verification WHERE operation_id=%s", (op,))
    fields = [f.name for f in record.description]
    assert fields == ["operation_id", "scope_id", "connection_id", "connection_version",
                      "remote_identity_version", "credential_version", "queryable", "query_ref",
                      "observation", "marked_at", "observed_at"] and record.fetchone()
    db.execute("CREATE ROLE aet_acceptor")
    verifier = lab.dual.web["role"](db, state.dsn, "aet_verifier", "operation_grants.sql")

    def check(*args, code=0, role=verifier):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "app.connectors.operations", *args],
            env={**os.environ, "VERIFIER_DATABASE_URL": role}, capture_output=True, text=True, timeout=20,
        )
        assert result.returncode == code, (result.returncode, result.stdout, result.stderr[-360:])
        assert peer.token not in result.stdout + result.stderr
        return result.stdout.strip()

    database = check()
    cmd = [op, "--database", database]
    ref, = db.execute("SELECT query_ref FROM verification WHERE operation_id=%s", (op,)).fetchone()
    deleted_ref = [str(ref), "--database", database]
    count = len(peer.events())
    check(str(uuid4()), "--database", database, code=1)
    check("bad-ref", "--database", database, code=2)
    check(*deleted_ref, role=os.environ["TASK_DATABASE_URL"], code=2)
    check(op, "--database", "wrong", code=2)
    check(*cmd, role=os.environ["TASK_DATABASE_URL"], code=2)
    assert len(peer.events()) == count
    check(*cmd, code=1)
    peer.complete(op)
    peer.fault("mismatch")
    check(*cmd, code=2)
    assert db.execute("SELECT 1 FROM verification WHERE operation_id=%s", (op,)).fetchone()
    peer.fault("ok")
    result = check(*deleted_ref)
    assert "已清除核实记录" in result
    after = len(peer.events())
    check(*cmd, code=1)
    check(*deleted_ref, code=1)
    assert after == len(peer.events())
    request(user, "tasks/" + receipt["root_id"], status=404)
    for table in ("verification", "mcp_trace", "intent", "operation"):
        assert not db.execute(f"SELECT 1 FROM {table} WHERE operation_id=%s", (op,)).fetchone()
    for table in ("task", "root_task", "revision"):
        assert not db.execute(f"SELECT 1 FROM {table} WHERE root_id=%s", (receipt["root_id"],)).fetchone()
    events = [e for e in business(peer) if e["arguments"]["operation_id"] == op]
    assert [e["tool"] for e in events] == ["transfer", "status", "status", "status"]
    assert not state.model.book
    emit("G02-02", retained=fields, after=0, wrong_database_requests=0, wrong_role_requests=0,
         result=result, task=404, model_calls=0, events=events, wrong_ref_requests=0, uuid_cleared=True)


if __name__ == "__main__":
    logging.disable(logging.INFO)
    with members() as state, warehouse("jobs") as peer, targets(peer):
        verify(state, peer)
