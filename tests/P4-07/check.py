"""Use real package, trial and worker roles. The independent warehouse owns the counters."""

import json
import logging
import sys
from pathlib import Path
from statistics import median
from time import perf_counter_ns
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "docs/verification/p4"), str(ROOT / "tests/P1-22")]

from entries import business, emit, execute, lab, members, publish, release, request, submit, targets, trial, warehouse
from personal import install_package, install_tool
from protocol import endpoint

MAP = "mcp-tools/map"
ARGS = {"date": "2026-12-01"}


def mapped(state, peer):
    user = state.user
    lab.dual.slot(state.admin)
    source = install_package(user, peer)
    request(state.owner, MAP, source, 409)
    request(user, MAP, source | {"version": 8}, 409)
    request(user, MAP, source | {"origin": "shared"}, 422)
    samples = []
    option = None
    for counter in range(6):
        offset = len(peer.events())
        start = perf_counter_ns()
        current = request(user, MAP, source)
        elapsed = perf_counter_ns() - start
        assert not option or option == current
        option = current
        events = peer.events()[offset:]
        assert [e["method"] for e in events] == ["initialize", "notifications/initialized", "tools/list"]
        emit("G03-map-request", sample=counter, elapsed_ns=elapsed,
             handling_ns=sum(e["handling_ns"] for e in events), business=0)
        samples.append(elapsed)
    emit("G03-map-median", warm_ns=median(samples[1:]), cold_ns=samples[0])
    assert peer.token not in str(option) and option["capabilities"] == ["invoke"]
    ref = option["ref"]
    assert ref["origin"] == "package" and ref["tool"] == "stock_agent"
    assert option in request(user, "agents")["options"]["connections"]
    assert not business(peer)
    emit("G03-map", tool=ref["tool"], version=ref["version"], pin=ref["id"],
         repeated="same pin", outsider=409, changed_version=409, business=0)

    aid, target = release(user, ref)
    message = json.dumps(ARGS)
    plan, receipt = trial(user, aid, message)
    assert plan["capability"]["actions"] == ["submit"]
    assert plan["capability"]["read_only"] and plan["external_fields"] == ["date"]
    execute(state, receipt)
    assert len(business(peer)) == 1 and not state.model.book
    emit("G03-live-trial", root=receipt["root_id"], trial=receipt["id"], fields=plan["external_fields"],
         actions=plan["capability"]["actions"], events=business(peer))

    samples = []
    admission = []
    for counter in range(6):
        offset = len(peer.events())
        start = perf_counter_ns()
        preview, receipt = submit(user, target, message)
        admitted = perf_counter_ns()
        assert not preview["writable"]
        execute(state, receipt)
        result = json.loads(request(user, "tasks/" + receipt["root_id"])["answer"])
        finished = perf_counter_ns()
        assert result == {"quantity": 12, "ref": "stock-B-2026-12-01"}
        events = peer.events()[offset:]
        assert [e["method"] for e in events] == [
            "initialize", "notifications/initialized", "tools/list", "tools/call",
        ]
        call = events[-1]
        assert call["arguments"] == ARGS and call["tool"] == ref["tool"]
        assert call["subject"] == peer.subject and call["version"] == 1
        samples.append(finished - start)
        admission.append(admitted - start)
        emit("G03-result", sample=counter, root=receipt["root_id"], authorized_projection=result,
             admission_ns=admission[-1], total_ns=samples[-1],
             handling_ns=sum(e["handling_ns"] for e in events), event=call)
    assert not state.model.book
    emit("G03-median", total_ns=median(samples[1:]), admission_ns=median(admission[1:]),
         cumulative_calls=len(business(peer)), extra=0)
    return source, ref, target


def counterexamples(state, peer, source, ref, target):
    user = state.user
    count = len(business(peer))
    for change in ("description", "schema", "output", "tools"):
        _, receipt = submit(user, target, json.dumps(ARGS))
        peer.drift(change)
        execute(state, receipt, "tool_denied")
        assert len(business(peer)) == count
        if change in ("description", "schema"):
            request(user, MAP, source, 409)
        emit("G03-drift", change=change, old_fingerprint="denied", new_calls=0)
    peer.drift("output")
    updated = request(user, MAP, source)["ref"]
    assert updated["fingerprint"] != ref["fingerprint"] and updated["id"] != ref["id"]
    request(user, "chat/preview", target, 409)
    old = request(user, "agents")["options"]["connections"]
    assert ref not in [option["ref"] for option in old]
    assert updated in [option["ref"] for option in old]
    meta = request(user, "settings/variables")["variables"]
    token = next(v for v in meta if v["name"] == "WAREHOUSE_TOKEN")
    path = "settings/variables/" + token["variable_id"]
    peer.rotate()
    assert user.patch(path, json=dict(version=token["version"], grants=token["grants"],
                                      value=peer.token)).status_code == 200
    assert updated not in [o["ref"] for o in request(user, "agents")["options"]["connections"]]
    rotated = request(user, MAP, source)["ref"]
    assert rotated["id"] != updated["id"]
    items = request(user, "settings/capabilities")["packages"]
    package = next(p for p in items if p["name"] == "个人乙仓")
    assert user.patch("settings/capabilities/" + package["package_id"],
                      json=dict(revision=package["revision"], enabled=False)).status_code == 200
    request(user, MAP, source, 409)
    assert rotated not in [o["ref"] for o in request(user, "agents")["options"]["connections"]]
    assert len(business(peer)) == count
    emit("G03-version", pins=[ref["id"], updated["id"], rotated["id"]], old_preview=409,
         disabled=409, new_calls=0)


def anonymous(state):
    calls = []
    with endpoint(calls) as url, targets(SimpleNamespace(url=url)):
        source = install_tool(state.user, url, "lookup", "无身份工具", fields=("number",))
        error = request(state.user, MAP, source, 409)["error"]
        assert error["code"] == "missing_subject" and not calls
        emit("G03-no-subject", status=409, reason=error["code"], business=0)


def jobs(state, peer):
    ref = publish(state.user, peer, name="作业乙仓", mode="jobs")
    aid, _ = release(state.user, ref, "调拨单项专家")
    plan, receipt = trial(state.user, aid, '{"quantity": 3}')
    assert plan["capability"]["actions"] == ["submit", "query", "read", "stop"]
    assert not business(peer)
    execute(state, receipt)
    posted, = business(peer)
    operation = posted["arguments"]["operation_id"]
    assert posted["tool"] == "transfer" and posted["arguments"] == {"operation_id": operation, "quantity": 3}
    path = f'trials/{receipt["id"]}/tasks/{receipt["root_id"]}/operations/{operation}'
    rev = {"revision_no": 1}
    assert request(state.user, path + "/remote-stop", rev)["requested"]
    peer.complete(operation)
    assert request(state.user, path + "/verify", rev)["observation"] == "succeeded"
    result = request(state.user, path + "/read", rev)["result"]
    assert result["quantity"] == 3 and result["ref"] == "transfer-" + posted["ref"]
    events = business(peer)
    assert [e["tool"] for e in events] == ["transfer", "stop", "status", "read"]
    assert all(e["arguments"] == {"operation_id": operation} for e in events[1:])
    assert not state.model.book
    emit("G03-job-trial", root=receipt["root_id"], operation=operation, declared=plan["capability"]["actions"],
         events=events, writes=sum(e["posted"] for e in events))


if __name__ == "__main__":
    logging.disable(logging.INFO)
    with members() as state, warehouse() as peer, warehouse("jobs") as job, targets(peer, job):
        source, ref, target = mapped(state, peer)
        counterexamples(state, peer, source, ref, target)
        anonymous(state)
        jobs(state, job)
        emit("G03-PASS")
