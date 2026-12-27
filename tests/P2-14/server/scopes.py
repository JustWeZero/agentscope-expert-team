"""Publish a workspace native definition and make two independent signed calls."""

import sys
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P2-07/server")]
from versions import chat, emit, environment, lab, request

from app.scheduler import queue

API = "workspace/agent-definitions"
SENTINEL = "私有草稿标记"
SKILL = "共享校对规则"


def once():
    return {"Idempotency-Key": uuid4().hex}


def target(user, aid, version=1):
    (row,) = [
        x
        for x in request(user, "chat/targets")["items"]
        if (x["origin"], x["agent_id"], x["version"]) == ("shared", aid, version)
    ]
    return {"resource_id": row["resource_id"], "version": version}


def write(user, path, body, status=200, *, tag=None, method="POST", key=None):
    headers = key or once()
    if tag:
        headers = headers | {"If-Match": tag}
    response = user.request(method, path, json=body, headers=headers)
    assert response.status_code == status, (
        path,
        response.status_code,
        response.json().get("error"),
    )
    return response.json()


def draft(user, aid):
    reply = user.get(f"{API}/{aid}/draft").raise_for_status()
    return reply.json(), reply.headers["ETag"]


def publish(user, aid, name, tag=None):
    tag = tag or draft(user, aid)[1]
    return write(user, f"{API}/{aid}/releases", {"name": name}, tag=tag)


@contextmanager
def members():
    accounts = {
        name: lab.integration.credentials(name) for name in ("owner", "member", "third")
    }
    with (
        patch.object(lab.integration, "credentials", accounts.__getitem__),
        environment() as state,
        lab.dual.web["client"](state.url) as owner,
        lab.dual.web["client"](state.url) as third,
    ):
        info = request(owner, "auth/login", accounts["owner"])
        public = next(
            w["workspace_id"] for w in info["workspaces"] if w["kind"] == "public"
        )
        state.owner = owner
        state.public = public
        state.third = third
        state.accounts = accounts
        request(state.user, API, status=403)
        for user in (owner, state.user):
            request(user, "auth/workspace", {"workspace_id": public})
        state.admin.execute(
            "INSERT INTO queue_policy VALUES(1,%s,true,20,20,'sandbox') ON CONFLICT DO NOTHING",
            (int(public),),
        )
        state.model.model = "chat-vision"
        state.model_ref = chat.publish_model(
            owner, state.model, "space-models", "chat", True
        ) | {"origin": "shared"}
        state.model.book.clear()
        yield state


def exercise(state):
    owner, one, two = state.owner, state.user, state.third
    assert request(owner, API)["manage"]
    assert not request(one, API)["manage"]
    skill = write(
        owner,
        API + "/skills",
        {"name": "proofread", "description": "校对", "text": SKILL, "load": "preload"},
        201,
    )
    body = {
        "kind": "native",
        "name": "文档分析",
        "instructions": SENTINEL,
        "model": state.model_ref,
        "tools": [{"name": "calculate"}, {"name": "file_list"}],
        "skills": [skill],
        "limits": {"max_output_tokens": 96, "timeout_seconds": 80},
    }
    key = once()
    aid = write(owner, API, body, 201, key=key)["id"]
    assert write(owner, API, body, 201, key=key)["id"] == aid
    write(owner, API, body | {"name": "冲突"}, 409, key=key)
    write(one, API, body, 403)
    path = f"{API}/{aid}"
    request(one, path + "/draft", status=403)
    doc, tag = draft(owner, aid)
    assert doc["permissions"]["unavailable"] == 0
    write(owner, path + "/draft", doc["content"], method="PUT", tag=tag)
    write(owner, path + "/draft", doc["content"], 412, method="PUT", tag=tag)
    write(owner, path + "/releases", {"name": "过期"}, 412, tag=tag)
    for invalid in (
        {"model": state.model_ref | {"origin": "personal"}},
        {"skills": [skill | {"version": 2}]},
        {"model": state.model_ref | {"id": "99999"}},
        {
            "kind": "supervisor",
            "candidates": [{"origin": "personal", "id": "1", "version": 1}],
        },
    ):
        write(owner, API, body | {"name": "未授权"} | invalid, 409)
    doc, tag = draft(owner, aid)
    assert (
        request(owner, path + "/preview", {}, **{"If-Match": tag})["instructions"]
        == SENTINEL
    )
    plan = {
        "agent_id": aid,
        "revision": doc["revision"],
        "mode": "live",
        "message": "试跑边界",
    }
    request(one, "trials/plan", plan, 404)
    preview = request(owner, "trials/plan", plan, 201)
    holder = lab.dual.slot(state.admin)
    trial = request(
        owner,
        "trials",
        {"plan_id": preview["plan_id"], "message": plan["message"]},
        201,
        **once(),
    )
    request(one, "trials/" + trial["id"], status=404)
    (record,) = request(owner, "trials")["items"]
    assert record["origin"] == "shared"
    request(owner, "agents/" + aid + "/draft", status=404)

    def answer(self, generation, _text, _call, stream):
        assert self.authorized()
        lab.original_chat(self, generation, chat.ANSWER, None, stream)

    with patch.object(lab.Handler, "chat", answer):
        offer = queue.scan(state.db, holder)
        assert offer
        ticket = queue.claim(state.db, holder, offer, timedelta(seconds=120))
        assert ticket and queue.apply(state.db, holder, ticket, "start")
        lab.run(state, ticket)
    assert request(owner, "trials/" + trial["id"])["snapshot"]["state"] == "done"
    assert SKILL in str(state.model.book[-1]["body"])
    emit("trial", isolated=True, mode="live", shared_skill=True)
    publish(owner, aid, "第一版", tag)
    assert len(request(owner, path + "/releases")["releases"]) == 1
    write(owner, path + "/releases", {"name": "过期"}, 412, tag=tag)
    request(two, "auth/register", state.accounts["third"], 201)
    request(two, "auth/workspace", {"workspace_id": state.public})
    for user in (one, two):
        for link in (API, "agents", path + "/releases/1", "chat/targets"):
            listing = request(user, link)
            assert (
                SENTINEL not in str(listing)
                and state.model.secret not in str(listing)
                and SKILL not in str(listing)
            )
    ref = {"id": aid, "origin": "shared", "version": 1}
    assert any(x["ref"] == ref for x in request(two, "agents")["options"]["candidates"])
    supervisor = write(
        owner,
        API,
        {
            "name": "报告主管",
            "kind": "supervisor",
            "model": state.model_ref,
            "candidates": [ref],
            "is_default": True,
        },
        201,
    )["id"]
    publish(owner, supervisor, "第一版")
    assert any(
        i["is_default"] and i["agent_id"] == supervisor
        for i in request(one, "chat/targets")["items"]
    )
    release = request(owner, path + "/releases")["releases"][0]
    assert release["impact"]["spaces"][0]["id"] == supervisor
    emit("publish", shared=aid, supervisor=supervisor, stale=412)
    outputs = []
    for user in (one, two):
        with (
            patch.object(state, "user", user),
            patch.object(lab.Handler, "chat", answer),
        ):
            selected = chat.attach(user, target(user, aid)) | {"mode": "mention"}
            receipt = chat.run(state, chat.command(user, selected))
            outputs.append(receipt)
            assert SENTINEL in str(state.model.book[-1]["body"]) and SKILL in str(
                state.model.book[-1]["body"]
            )
    for user, other in zip((one, two), reversed(outputs), strict=True):
        request(user, "tasks/" + other["root_id"], status=404)
        request(user, "conversations/" + other["conversation_id"], status=404)
        request(user, "files?root_id=" + other["root_id"], status=404)
    emit("isolated", roots=[r["root_id"] for r in outputs], scopes=2)
    private, rid = chat.bind(one, state.model_ref)
    request(two, f"agents/{private}/draft", status=404)
    assert str(rid) not in [
        item["resource_id"] for item in request(two, "chat/targets")["items"]
    ]
    write(owner, path + "/releases/1/disable", {})
    assert request(one, "chat/targets")["default_unavailable"]
    assert not [
        r for r in request(two, "chat/targets")["items"] if r["origin"] == "shared"
    ]
    emit("disabled", candidate=True, supervisor=True, personal_private=True)


if __name__ == "__main__":
    with members() as state:
        exercise(state)
    emit("PASS")
