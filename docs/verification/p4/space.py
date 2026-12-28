"""G09 independent two-member test, formal entries against a real out-of-process service."""
from entries import (business, emit, execute, lab, members, publish, release, request,
                     submit, targets, warehouse, write)
from connections import write as manage


def pick(user, aid, origin="shared"):
    row, = [item for item in request(user, "chat/targets")["items"]
            if item["agent_id"] == aid and item["origin"] == origin]
    return dict(resource_id=row["resource_id"], version=row["version"], mode="mention")


def test_members(state, peer):
    admin, one, two = state.owner, state.user, state.third
    lab.dual.slot(state.admin)
    request(two, "auth/register", state.accounts["third"], 201)
    request(two, "auth/workspace", {"workspace_id": state.public})
    before = request(one, "chat/targets")["items"]
    ref = publish(admin, peer, name="空间乙仓", mode="jobs", shared=True)
    assert request(one, "chat/targets")["items"] == before and not business(peer)
    base = "workspace/agent-connections/" + ref["id"]
    assert ref["origin"] == "shared"
    aid, _ = release(admin, ref, name="公共调拨", workspace=True)
    personal, private = release(one, ref)
    public = pick(two, aid)
    assert private["resource_id"] != public["resource_id"]
    for client in (one, two):
        request(client, base + "/draft", status=403)
        for path in ("agents", "chat/targets", "workspace/agent-definitions"):
            assert peer.token not in str(request(client, path))
    request(two, "chat/preview", private, 409)
    assert not business(peer)
    message = '{"quantity":8}'
    receipts = []
    for user, target, other in ((one, private, two), (two, public, one)):
        plan, receipt = submit(user, target, message)
        assert plan["capability"]["subject"] == peer.subject
        execute(state, receipt)
        path = "tasks/" + receipt["root_id"]
        row = request(user, path)
        operation, = row["verification"]
        op = path + "/operations/" + operation["operation_id"]
        trace = request(user, op + "/context")
        assert trace["connection_id"] == ref["id"] and trace["credential_version"] == 1
        request(other, path, status=404)
        request(other, op + "/context", status=404)
        request(other, op + "/verify", {"revision_no": 1}, 404)
        emit("G09-member", root=receipt["root_id"], target=target, trace=trace, oid=operation["operation_id"])
        receipts.append((op, receipt, target, plan))
    assert len(business(peer)) == 2 and not state.model.book
    assert len({event["arguments"]["operation_id"] for event in business(peer)}) == 2
    draft = request(admin, base + "/draft")
    manage(admin, base, draft=draft, method="DELETE", status=409)
    manage(admin, base + "/versions/1/disable", draft=draft)
    for user, (op, receipt, target, plan) in zip((one, two), receipts, strict=True):
        request(user, "chat/preview", target, 409)
        write(user, "tasks", target | dict(command="submit", message=message, fingerprint=plan["fingerprint"]), 409)
        assert request(user, op + "/verify", {"revision_no": 1})["observation"] == "accepted"
    assert [e["tool"] for e in business(peer)] == ["transfer", "transfer", "status", "status"]
    emit("G09-disabled", after_writes=0, stale=409, retained_reads=2, events=business(peer))


if __name__ == "__main__":
    with members() as state, warehouse("jobs") as peer, targets(peer):
        test_members(state, peer)
