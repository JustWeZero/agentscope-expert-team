"""Publication races, frozen requests, role changes, and pre-send revocation."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from unittest.mock import patch

import httpx
from scopes import (
    API,
    chat,
    draft,
    emit,
    lab,
    members,
    once,
    publish,
    queue,
    request,
    target,
    write,
)

from app.catalog.space_models import for_execution
from app.gateway import Turn, failure
from app.runner.budget import Budget


def enqueue(state, selection):
    holder = lab.dual.slot(state.admin)
    body = chat.command(state.user, selection | {"mode": "mention"}, "核验稿件")
    receipt = request(state.user, "tasks", body, **once())
    return holder, receipt, body


def claim(state, holder, receipt):
    offer = queue.scan(state.db, holder)
    assert offer and offer.message.root_id == receipt["root_id"]
    ticket = queue.claim(state.db, holder, offer, timedelta(seconds=120))
    assert ticket and queue.apply(state.db, holder, ticket, "start")
    return ticket


def fail_before_connect(state, selection):
    holder, receipt, body = enqueue(state, selection)
    ticket = claim(state, holder, receipt)
    db = state.db
    turn = Turn(db, holder, ticket, state.gateway.broker)
    with turn.authorized() as scope:
        gateway = for_execution(db, scope, turn.msg, state.gateway)
    turn.broker = gateway.broker
    _, prompt = turn.read()
    checkpoint = lab.Checkpoints(db, holder, ticket, state.store)
    assert checkpoint.begin(
        prompt.step_no,
        prompt.input_hash(),
        prompt.call_path,
        on_begin=Budget(turn).charge,
    )
    seen = len(state.model.book)
    with patch.object(
        gateway, "_request", side_effect=httpx.ConnectTimeout("controlled")
    ):
        result = asyncio.run(gateway.call(db, holder, ticket, prompt, turn.progress))
    assert (
        result.retry_safe
        and result.outcome == "pre_send_unavailable"
        and len(state.model.book) == seen
    )
    with turn.authorized() as scope:
        turn.publish(scope, reason=failure(result.outcome))
    path = "tasks/" + receipt["root_id"]
    snapshot = request(state.user, path)
    (retry,) = [r for r in snapshot["allowed_actions"] if r["command"] == "retry"]
    return path, retry, body


def race(players, call):
    gate = Barrier(2, timeout=15)

    def perform(user):
        gate.wait()
        return call(user).status_code

    with ThreadPoolExecutor(2) as pair:
        statuses = sorted(pair.map(perform, players))
    assert statuses == [200, 412], statuses
    return statuses


def exercise(state):
    owner, member, second = state.owner, state.user, state.third
    info = request(second, "auth/register", state.accounts["third"], 201)
    request(second, "auth/workspace", {"workspace_id": state.public})
    role = f"spaces/{state.public}/members/{info['principal_id']}"
    assert owner.patch(role, json={"role": "admin"}).status_code == 204
    assert request(second, API)["manage"]
    body = {
        "name": "校对",
        "kind": "native",
        "model": state.model_ref,
        "instructions": "pinned-v1",
    }
    aid = write(second, API, body, 201)["id"]
    path = f"{API}/{aid}"
    publish(second, aid, "首版")
    first = target(member, aid)
    holder, receipt, _ = enqueue(state, first)
    doc, tag = draft(owner, aid)
    edits = race(
        [owner, second],
        lambda who: who.put(
            path + "/draft",
            json=doc["content"] | {"instructions": "pinned-v2"},
            headers=once() | {"If-Match": tag},
        ),
    )
    tag = draft(owner, aid)[1]
    releases = race(
        [owner, second],
        lambda who: who.post(
            path + "/releases",
            json={"name": "新版"},
            headers=once() | {"If-Match": tag},
        ),
    )
    assert len(request(owner, path + "/releases")["releases"]) == 2
    assert owner.patch(role, json={"role": "member"}).status_code == 204
    request(second, path + "/draft", status=403)
    write(second, path + "/releases/1/disable", {}, 403)
    v2 = target(member, aid, 2)
    assert first["resource_id"] == v2["resource_id"]
    other = request(owner, "spaces", {"name": "跨空间反例"}, 201)["workspace_id"]
    request(owner, "auth/workspace", {"workspace_id": other})
    request(owner, path + "/draft", status=404)
    write(owner, API, body, 409)
    request(owner, "auth/workspace", {"workspace_id": state.public})
    emit(
        "edit",
        concurrent=edits,
        publish=releases,
        versions=2,
        demoted=403,
        cross_workspace=404,
    )

    def answer(self, generation, _text, _call, stream):
        assert self.authorized()
        lab.original_chat(self, generation, chat.ANSWER, None, stream)

    with patch.object(lab.Handler, "chat", answer):
        ticket = claim(state, holder, receipt)
        assert ticket.offer.message.version == 1
        lab.run(state, ticket)
        delivered = str(state.model.book[-1]["body"])
        assert "pinned-v1" in delivered and "pinned-v2" not in delivered
        run = chat.run(state, chat.command(member, v2 | {"mode": "mention"}))
        delivered = str(state.model.book[-1]["body"])
        assert "pinned-v2" in delivered and "pinned-v1" not in delivered
    for item in (receipt, run):
        for prefix, ident in (
            ("tasks/", item["root_id"]),
            ("conversations/", item["conversation_id"]),
        ):
            uri = prefix + ident + "/events"
            assert request(member, uri)["events"]
            request(second, uri, status=404)
    with lab.dual.web["client"](state.url) as bearer:
        token = request(
            member,
            "auth/keys",
            {
                "name": "api",
                "expires_at": (datetime.now(UTC) + timedelta(minutes=20)).isoformat(),
            },
            201,
        )
        bearer.headers["Authorization"] = "Bearer " + token["token"]
        assert request(bearer, path + "/releases/1")["version"] == 1
        request(bearer, path + "/draft", status=403)
        assert target(bearer, aid) == first
        with (
            patch.object(lab.Handler, "chat", answer),
            patch.object(state, "user", bearer),
        ):
            chat.run(state, chat.command(bearer, v2 | {"mode": "mention"}))
    emit("pinned", versions=[1, 2], principal_credential=True, foreign_events=404)

    restored = write(owner, path + "/releases/1/restore", {}, tag=draft(owner, aid)[1])
    assert restored["content"]["instructions"] == "pinned-v1"
    shared_ref = {"origin": "shared", "id": aid, "version": 1}
    private = request(
        member,
        "agents",
        {
            "kind": "supervisor",
            "name": "内部",
            "model": state.model_ref,
            "candidates": [shared_ref],
        },
        201,
        **once(),
    )["id"]
    private_path = f"agents/{private}"
    tag = member.get(private_path + "/draft").raise_for_status().headers["etag"]
    request(member, private_path + "/releases", {"name": "个人版"}, **{"If-Match": tag})
    impact = request(owner, path + "/releases")["releases"][-1]["impact"]
    assert impact["personal"] == 1 and "内部" not in str(impact)
    retry_path, retry, body = fail_before_connect(state, first)
    pending, queued, _ = enqueue(state, v2)
    cached = claim(state, pending, queued)
    posts = len(state.model.book)
    write(owner, path + "/releases/1/disable", {})
    denied = request(member, retry_path + "/retry", retry, 409, **once())
    assert denied["error"]["code"] == "release_revoked"
    request(member, "tasks", body, 409, **once())
    assert (
        request(member, "conversations/" + receipt["conversation_id"])["state"]
        == "done"
    )
    assert not request(member, private_path + "/releases")["releases"][0]["available"]
    assert target(member, aid, 2) == v2
    assert queue.check(state.db, pending, cached)
    model = state.model_ref
    request(
        owner, "space-models/" + model["id"] + "/disable", {"version": model["version"]}
    )
    assert queue.check(state.db, pending, cached) is None
    request(member, "chat/preview", v2 | {"mode": "mention"}, 409)
    assert len(state.model.book) == posts
    emit(
        "revoked",
        private_count=impact["personal"],
        old_history=True,
        unrelated_version=True,
        retry=409,
        old_lease=False,
        new_calls=0,
    )


if __name__ == "__main__":
    with members() as state:
        exercise(state)
    emit("PASS")
