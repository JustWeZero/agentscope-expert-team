"""G03. Delegate the member's own mapped package, then revoke it without changing the supervisor."""

import json
import os
import sys
from unittest.mock import patch

import httpx

from mixed import (
    DAY,
    ROOT,
    business,
    emit,
    graph,
    live_model,
    members,
    pick,
    publish,
    publish_model,
    release,
    request,
    schedule,
    submit,
    targets,
    warehouse,
)
from live import publish as personal

sys.path.insert(0, str(ROOT / "tests/P4-07"))
from personal import install_package


def no_inbound(state):
    rpc = dict(jsonrpc="2.0", method="initialize", id=1, params={})
    with httpx.Client(base_url=state.url, trust_env=False) as anonymous:
        codes = {
            path: anonymous.post(path, json=rpc).status_code
            for path in ("/mcp", "/api/v1/mcp")
        }
    assert all(code in (403, 404, 405) for code in codes.values()), codes
    return codes


def check(state, peer):
    user = state.user
    before = no_inbound(state)
    shared = publish(state.owner, peer, shared=True)
    release(state.owner, shared, name="空间查询", workspace=True)
    assert no_inbound(state) == before and not business(peer)
    package = install_package(user, peer)
    pin = request(user, "mcp-tools/map", package)["ref"]
    aid, _ = release(user, pin, name="个人包查询")
    ref = dict(origin="personal", id=aid, version=1)
    sup, _ = personal(
        state,
        kind="supervisor",
        name="个人查询主管",
        candidates=[ref],
        instructions="首次必须派给乙仓，inputs 仅填 date 字段 2026-12-01。有回执后直接答复数量及引用。",
        team=dict(
            steps=[
                dict(
                    key="乙仓",
                    candidate=ref,
                    read_only=True,
                    allowed_tools=["stock_agent"],
                    input_fields=["date"],
                    output_fields=["quantity", "ref"],
                )
            ]
        ),
    )
    target = pick(user, dict(origin="personal", id=sup, version=1))
    plan, receipt = submit(user, target, "请核对乙仓 2026-12-01 数量，列明来源。")
    (cap,) = plan["delegated"]
    assert cap["read_only"] and cap["candidate"] == ref and cap["fields"] == ["date"]
    assert cap["actions"] == ["submit"] and not business(peer)
    root = receipt["root_id"]
    schedule(state, root, "waiting")
    schedule(state, root, "done", external=True)
    (child,) = graph(state, root)
    assert json.loads(child["body"]) == {"quantity": 12, "ref": "stock-B-" + DAY}
    schedule(state, root, "done")
    view = request(user, "tasks/" + root)
    assert "12" in view["answer"] and len(view["sources"]) == 1
    assert view["sources"][0]["task_id"] == str(child["task_id"])
    source = next(
        p
        for p in request(user, "settings/capabilities")["packages"]
        if p["name"] == "个人乙仓"
    )
    assert (
        user.patch(
            "settings/capabilities/" + source["package_id"],
            json=dict(revision=source["revision"], enabled=False),
        ).status_code
        == 200
    )
    request(user, "chat/preview", target, 409)
    (event,) = business(peer)
    assert event["arguments"] == {"date": DAY}
    emit(
        "M4-package",
        root=root,
        child=child,
        event=event,
        source=view["sources"],
        revoked=409,
        inbound=before,
    )


if __name__ == "__main__":
    service = live_model()
    assert service.provider == "deepseek"
    with (
        members() as state,
        patch.dict(os.environ, AET_MODEL_TARGETS=json.dumps([service.target])),
        warehouse() as peer,
        targets(peer),
    ):
        publish_model(state, service)
        check(state, peer)
