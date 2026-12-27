"""Exercise organization presets through real sessions, queue, runner and loopback model."""

import sys
from pathlib import Path
from statistics import median
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/e2e/p1/personal")]
import scenario as lab

from app.catalog import presets
from app.catalog.space_models import for_execution
from app.models.broker import Broker
from app.models.gateway import Gateway
from app.storage import scoped
from contracts.models import Blocked

post = lab.post
emit = lab.emit


def once():
    return {"Idempotency-Key": uuid4().hex}


def get(user, path):
    return user.get(path).raise_for_status().json()


def publish_model(state, owner):
    model = state.model
    model.model = "distribution-live"
    model.book.clear()
    draft = post(
        owner,
        "models",
        {
            "provider": lab.TARGET,
            "model": model.model,
            "credential": model.secret,
            "protocol": "chat",
            "stream": True,
            "temperature": 0.0,
            "max_output_tokens": 256,
            "context_limit": model.context_limit,
        },
        201,
    )
    target = "models/" + draft["id"]
    revision = {"version": draft["version"]}
    with patch.object(lab.Handler, "chat", lab.original_chat):
        assert post(owner, target + "/verify", revision)["status"] == "verified"
    assert len(model.book) == 2
    assert post(owner, target + "/publish", revision)["status"] == "published"
    return {"id": draft["id"], "origin": "personal", **revision}


def publish(user, agent):
    path = "agents/" + agent
    head = user.get(path + "/draft").raise_for_status()
    return post(
        user,
        path + "/releases",
        {"name": "正式版"},
        headers={"If-Match": head.headers["ETag"]},
    )


def distribute(owner, selection):
    start = perf_counter()
    preview = post(owner, "presets/preview", selection)
    assert preview["eligible"], preview["missing"]
    apply = selection | {"fingerprint": preview["fingerprint"]}
    result = post(owner, "presets/apply", apply)
    ms = round((perf_counter() - start) * 1000, 2)
    repeated = []
    for _ in range(5):
        start = perf_counter()
        assert post(owner, "presets/apply", apply) == result | {"created": False}
        repeated.append(round((perf_counter() - start) * 1000, 2))
    emit(
        "apply",
        targets=len(preview["targets"]),
        elapsed_ms=ms,
        repeated_ms=repeated,
        median_repeat_ms=median(repeated),
        **result,
    )
    return result["grant_id"]


def exercise(state, owner, accounts):
    member = state.user
    person = get(member, "auth/me")
    root = post(owner, "auth/login", accounts["owner"])
    personal = next(
        s["workspace_id"] for s in root["workspaces"] if s["kind"] == "personal"
    )
    post(owner, "auth/workspace", {"workspace_id": personal})
    model = publish_model(state, owner)
    agent = post(
        owner,
        "agents",
        {
            "name": "核对员",
            "kind": "native",
            "model": model,
            "instructions": "核对请求并简短回答。",
            "tools": [{"name": "calculate"}],
        },
        201,
        headers=once(),
    )["id"]
    publish(owner, agent)
    base = {
        "source_id": agent,
        "version": 1,
        "all_spaces": True,
        "include_future": True,
    }
    assert get(member, "presets")["items"] == []
    assert member.post("presets/preview", json=base).status_code == 403
    assert (
        member.get("presets", headers={"Authorization": "Bearer invalid"}).status_code
        == 403
    )
    assert get(owner, "presets")["sources"][0]["source_id"] == agent
    first = distribute(owner, base)
    assert state.model.secret not in str(get(member, "presets"))
    (original,) = get(member, "presets")["items"]
    assert original["name"] == "核对员"
    assert member.post("presets/" + first + "/revoke", json={}).status_code == 403
    workspace = post(owner, "spaces", {"name": "未来空间"}, 201)["workspace_id"]
    uid = person["principal_id"]
    post(owner, f"spaces/{workspace}/invitations", {"principal_id": uid}, 201)
    current = post(member, "auth/login", accounts["member"])
    assert current["workspace_id"] == workspace
    scope = lab.integration.actor_scope(state.admin, current)
    state.admin.execute(
        "INSERT INTO queue_policy VALUES(1,%s,true,20,20,'sandbox')", (int(workspace),)
    )
    (item,) = get(member, "presets")["items"]
    assert item["resource_id"] != original["resource_id"]
    ref = {"origin": "preset", "id": item["resource_id"], "version": 1}
    options = get(member, "agents")
    assert [c["ref"] for c in options["options"]["candidates"]] == [ref]
    assert not options["options"]["models"] and len(options["items"]) == 1
    rid = int(item["resource_id"])
    link = state.admin.execute(
        "SELECT binding_ref FROM model_binding WHERE scope_id=%s AND resource_id=%s AND version=1",
        (scope.scope_id, rid),
    ).fetchone()[0]
    state.expert = SimpleNamespace(resource_id=rid, version=1, binding_ref=link)
    state.gateway = Gateway(Broker("live", []))

    def answer(self, generation, _text, _call, stream):
        body = self.server.book[-1]["body"]
        assert self.authorized() and body["model"] == state.model.model
        assert [t["function"]["name"] for t in body["tools"]] == ["calculate"]
        assert "核对请求并简短回答。" in str(body["messages"])
        lab.original_chat(self, generation, "已核对", None, stream)

    with patch.object(lab.Handler, "chat", answer):
        lab.run(state, lab.submit(state, 0))
    assert len(state.model.book) == 1
    assert post(member, "auth/login", accounts["member"])["workspace_id"] == workspace
    assert get(member, state.path)["answer"] == "已核对"
    emit("invited", workspace=workspace, posts=1, reopened=True)
    copy = f"presets/{rid}/copy"
    key = once()
    draft = post(member, copy, {"version": 1}, 201, headers=key)
    assert post(member, copy, {"version": 1}, 201, headers=key) == draft
    doc = get(member, "agents/" + draft["id"] + "/draft")
    assert doc["revision"] == 1
    content = doc["content"]
    assert content["instructions"] == "核对请求并简短回答。"
    assert not any(
        content[k]
        for k in ("model", "tools", "skills", "connection", "candidates", "is_default")
    )
    assert state.model.secret not in str(doc)
    assert get(member, "agents/" + draft["id"] + "/releases") == {"releases": []}
    assert owner.get("agents/" + draft["id"] + "/draft").status_code == 404
    assert (
        member.post(
            "presets/" + original["resource_id"] + "/copy",
            json={"version": 1},
            headers=once(),
        ).status_code
        == 404
    )
    emit("copy", private=True, history=0, bindings=0)
    post(owner, "auth/workspace", {"workspace_id": personal})
    second = distribute(
        owner, {"source_id": agent, "version": 1, "workspace_ids": [workspace]}
    )
    stale = post(owner, "presets/preview", base)
    post(owner, "presets/" + first + "/revoke", {})
    assert (
        owner.post(
            "presets/apply", json=base | {"fingerprint": stale["fingerprint"]}
        ).status_code
        == 409
    )
    assert get(member, "presets")["items"] == [item]
    assert state.admin.execute(
        "SELECT count(*) FROM preset_receiver WHERE scope_id=%s AND agent_id=%s",
        (scope.scope_id, int(agent)),
    ).fetchone() == (1,)
    post(owner, "auth/workspace", {"workspace_id": workspace})
    assert (
        member.post(f"presets/{second}/restrict", json={"blocked": True}).status_code
        == 403
    )
    post(owner, f"presets/{second}/restrict", {"blocked": True})
    assert not get(member, "presets")["items"]
    assert not get(member, "conversations")["experts"]
    denied = member.post(
        "tasks",
        json={
            "resource_id": str(rid),
            "version": 1,
            "command": "submit",
            "message": "已停用",
        },
        headers=once(),
    )
    assert denied.status_code in (403, 404, 409) and len(state.model.book) == 1
    assert member.post(copy, json={"version": 1}, headers=once()).status_code == 404
    with scoped(state.db, scope), pytest.raises(Blocked):
        for_execution(state.db, scope, state.expert, state.gateway)
    post(owner, "auth/workspace", {"workspace_id": personal})
    publish(owner, agent)
    update = distribute(owner, base | {"version": 2})
    assert not get(member, "presets")["items"]
    post(owner, "auth/workspace", {"workspace_id": workspace})
    post(owner, f"presets/{update}/restrict", {"blocked": False})
    assert [i["version"] for i in get(member, "presets")["items"]] == [2, 1]
    assert [i["version"] for i in get(member, "conversations")["experts"]] == [2]
    with scoped(state.db, scope):
        gateway = for_execution(state.db, scope, state.expert, state.gateway)
        assert (
            presets.load(state.db, scope, state.expert, gateway.broker)[1].model
            == state.model.model
        )
    emit(
        "restrictions",
        duplicates=0,
        retained_after_update=True,
        stale=409,
        restored=True,
    )
    post(owner, "auth/workspace", {"workspace_id": personal})
    supervisor = post(
        owner,
        "agents",
        {
            "name": "主管",
            "kind": "supervisor",
            "model": model,
            "candidates": [{"origin": "personal", "id": agent, "version": 1}],
        },
        201,
        headers=once(),
    )["id"]
    publish(owner, supervisor)
    selection = {"source_id": supervisor, "version": 1, "workspace_ids": [workspace]}
    assert not post(owner, "presets/preview", base | {"source_id": supervisor})[
        "eligible"
    ]
    restored = distribute(owner, base)
    complete = post(owner, "presets/preview", base | {"source_id": supervisor})
    assert complete["eligible"] and not complete["missing"]
    post(owner, "presets/" + restored + "/revoke", {})
    assert not post(owner, "presets/preview", base | {"source_id": supervisor})[
        "eligible"
    ]
    emit("required_expert", future_coverage=[False, True, False])
    distribute(owner, selection)
    assert any(i["kind"] == "supervisor" for i in get(member, "presets")["items"])
    stale = post(owner, "presets/preview", selection)
    post(owner, f"agents/{agent}/releases/1/disable", {})
    assert (
        owner.post(
            "presets/apply", json=selection | {"fingerprint": stale["fingerprint"]}
        ).status_code
        == 409
    )
    assert [i["version"] for i in get(member, "presets")["items"]] == [2]
    assert not post(owner, "presets/preview", selection)["eligible"]
    post(owner, f"models/{model['id']}/disable", {"version": model["version"]})
    assert not get(member, "presets")["items"]
    assert not post(owner, "presets/preview", base | {"version": 2})["eligible"]
    emit("disable", blocked_supervisor=True, model_blocked=True)


def main():
    accounts = {name: lab.integration.credentials(name) for name in ("owner", "member")}
    with (
        patch.object(lab.integration, "credentials", accounts.__getitem__),
        lab.fixture() as state,
        lab.dual.web["client"](state.url) as owner,
    ):
        exercise(state, owner, accounts)
    emit("PASS")


if __name__ == "__main__":
    main()
