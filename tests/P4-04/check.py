"""Real owner requests, unknown submissions and original-number verification."""

import logging
import sys
from pathlib import Path
from statistics import median
from time import perf_counter_ns

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "docs/verification/p4"), str(ROOT / "tests/P3-07")]
from entries import business, emit, execute, lab, members, publish, release, request, submit, targets, warehouse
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
    _, target = release(user, ref)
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
    posted, *queries = business(peer)
    assert len(queries) == 9
    assert all(e["tool"] == "status" and e["arguments"] == {"operation_id": op} for e in queries)
    assert sum(e["posted"] for e in business(peer)) == 1
    emit("X40-verify", status="succeeded", writes=1, queries=len(queries), samples_ms=samples,
         median_ms=median(samples), handling_ns=[e["handling_ns"] for e in queries[-6:-1]], events=queries)


if __name__ == "__main__":
    logging.disable(logging.INFO)
    with members() as state, warehouse("jobs") as peer, targets(peer):
        verify(state, peer)
