"""Run a member's external definition through the normal trial and chat APIs."""

import json
import sys
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "tests" / folder) for folder in ("e2e/p2", "P4-02", "e2e/external")]
from authority import RUN, lab, members, request
from scopes import emit, write
from connections import publish, targets
from warehouse import warehouse


def release(user, ref, name="库存核对", *, workspace=False):
    prefix = "workspace/agent-definitions" if workspace else "agents"
    doc = {"kind": "external", "name": name, "connection": ref, "responsibilities": "只核对已选择的记录"}
    aid = write(user, prefix, doc, 201)["id"]
    base = f"{prefix}/{aid}"
    draft = user.get(base + "/draft").raise_for_status()
    assert draft.json()["content"]["connection"] == ref
    write(user, base + "/releases", {"name": "已核对"}, tag=draft.headers["etag"])
    item, = [item for item in request(user, "chat/targets")["items"]
             if item["agent_id"] == aid and item["kind"] == "external"]
    return aid, dict(mode="mention", resource_id=item["resource_id"], version=item["version"])


def business(peer):
    return [e for e in peer.events() if e["method"] == "tools/call"]


def execute(state, receipt, outcome="done"):
    return RUN(state.db, state.admin, state.gateway, state.store, receipt["root_id"], outcome=outcome)


def submit(user, target, message, **kwargs):
    selection = target | kwargs
    preview = request(user, "chat/preview", selection)
    receipt = write(user, "tasks", dict(**selection, command="submit", message=message,
                                       fingerprint=preview["fingerprint"]))
    return preview, receipt


def trial(user, aid, message, mode="live", read_only=False):
    plan = request(user, "trials/plan", dict(agent_id=aid, revision=2, mode=mode, message=message,
                                              read_only=read_only), 201)
    return plan, write(user, "trials", dict(plan_id=plan["plan_id"], message=message), 201)


def queries(state, peer):
    user = state.user
    lab.dual.slot(state.admin)
    ref = publish(user, peer)
    aid, target = release(user, ref)
    message = json.dumps({"date": "2026-12-01"})
    before = request(user, "chat/preview", target)
    assert not business(peer) and "date" in str(before) and not before["writable"]
    assert peer.token not in str(before)
    for mode in ("simulate", "live", "mention"):
        start = perf_counter()
        if mode == "mention":
            plan, receipt = submit(user, target, message)
        else:
            plan, receipt = trial(user, aid, message, mode)
        admitted = perf_counter()
        assert peer.token not in str(plan)
        execute(state, receipt)
        if mode == "live":
            request(user, "trials/plan", dict(agent_id=aid, revision=2, mode=mode,
                    trial_id=receipt["id"], message=message), 409)
        finished = perf_counter()
        calls = business(peer)
        assert len(calls) == {"simulate": 0, "live": 1, "mention": 2}[mode]
        assert all(e["arguments"] == {"date": "2026-12-01"} and e["tool"] == "stock_agent" for e in calls)
        assert not state.model.book
        emit("G05-entry", mode=mode, root=receipt["root_id"], fields=plan["external_fields"],
             admission_ms=round((admitted-start)*1000, 3), run_ms=round((finished-admitted)*1000, 3),
             cumulative_calls=len(calls), model_posts=0)
    view = request(user, "tasks/" + receipt["root_id"])
    assert view["state"] == "done" and json.loads(view["answer"])["quantity"] == 12
    request(user, "chat/preview", target | {"conversation_id": receipt["conversation_id"]}, 409)
    request(user, "chat/preview", target | {"mode": "chat"}, 409)
    request(state.owner, "tasks/" + receipt["root_id"], status=404)
    assert user.delete("conversations/" + receipt["conversation_id"]).status_code == 204
    request(user, "tasks/" + receipt["root_id"], status=404)
    assert len(business(peer)) == 2
    emit("G05-query", status="PASS", result="stock-B-2026-12-01", calls=2, other=404, deleted=404)


if __name__ == "__main__":
    with members() as state, warehouse() as peer, targets(peer):
        queries(state, peer)
