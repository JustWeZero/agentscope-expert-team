"""Exercise member views and one-shot runs against the published workspace versions."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "docs/verification/p4"))
from connections import spec, write
from entries import (
    business,
    emit,
    execute,
    lab,
    members,
    release,
    request,
    submit,
    targets,
    warehouse,
)


def keys(value):
    if isinstance(value, dict):
        for key, field in value.items():
            yield key
            yield from keys(field)
    if isinstance(value, list):
        for field in value:
            yield from keys(field)


def exercise(state, peer):
    admin, member = state.owner, state.user
    assert request(member, "auth/me")["workspace_id"] == state.public
    model = "space-models/" + state.model_ref["id"]
    body = {"version": state.model_ref["version"]}
    assert request(member, model + "/bind", body)["resource_id"]
    request(member, model + "/publish", body, 403)
    request(member, model + "/impact", status=403)

    base = "workspace/agent-connections"
    draft = write(admin, base, spec(peer), status=201)
    path = base + "/" + draft["id"]
    draft = write(admin, path + "/detect", draft=draft)
    trial = write(
        admin,
        path + "/trial",
        {"tool": "stock_agent", "arguments": {"date": "2026-12-01"}},
        draft=draft,
    )
    assert set(trial) == {"result"} and trial["result"]["quantity"] == 12
    released = write(admin, path + "/publish", {"name": "仓储 1"}, draft=draft)
    ref = released["versions"][0]["references"][0]
    assert ref["origin"] == "shared"
    aid, _ = release(admin, ref, workspace=True)
    expert = "workspace/agent-definitions"
    route = expert + "/" + aid
    for protected in (path + "/draft", path + "/versions/1/impact", route + "/draft"):
        request(member, protected, status=403)
    write(member, path + "/publish", {"name": "越权"}, draft=draft, status=403)
    for url in (
        "space-models",
        model,
        base,
        path + "/versions/1",
        expert,
        route + "/releases/1",
        "chat/targets",
    ):
        data = request(member, url)
        assert peer.token not in str(data) and state.model.secret not in str(data)
        if url == "chat/targets":
            (item,) = [
                i
                for i in data["items"]
                if i["kind"] == "external" and i["agent_id"] == aid
            ]
            target = {k: item[k] for k in ("resource_id", "version")}
            cap = item["capability"]
            assert (
                cap.pop("endpoint") == peer.url
            )  # The preview names the approved recipient.
        forbidden = {
            "credential",
            "credential_id",
            "credential_version",
            "sealed",
            "token",
            "secret",
            "draft",
            "endpoint",
            "report",
            "impact",
            "instructions",
            "binding_ref",
        }
        assert not forbidden.intersection(keys(data)), (
            url,
            forbidden.intersection(keys(data)),
        )
        emit("X49-member", path=url, fields=sorted(data), forbidden=[])
    assert ref in request(member, path + "/versions/1")["references"]
    lab.dual.slot(state.admin)
    _preview, receipt = submit(
        member, target | {"mode": "once"}, json.dumps({"date": "2026-12-01"})
    )
    assert "result" not in receipt and len(business(peer)) == 1
    execute(state, receipt)
    completed = request(member, "tasks/" + receipt["root_id"])
    assert completed["mode"] == "once" and completed["state"] == "done"
    assert len(business(peer)) == 2
    emit(
        "X49-once",
        immediate=list(trial),
        receipt=sorted(receipt),
        final=completed["state"],
        calls=2,
        management_denied=403,
    )


if __name__ == "__main__":
    with warehouse() as peer, members() as state, targets(peer):
        exercise(state, peer)
