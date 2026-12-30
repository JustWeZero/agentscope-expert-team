"""Exercise chat disclosure as a member with a deployment preset and a personal release."""

import base64
import sys
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests/P2-07/server")]
from versions import chat, environment, lab, request
from bindings import bind

from app.catalog import presets
from app.models.broker import Broker, Connection
from app.models.gateway import Gateway
from app.scheduler import queue
from app.storage import Scope


def publish(state, provider, base, mode="live"):
    owner = Scope(*state.admin.execute(
        """SELECT scope_id,org_id,workspace_id,principal_id FROM membership
           JOIN principal USING(org_id,principal_id) WHERE is_owner ORDER BY scope_id LIMIT 1"""
    ).fetchone())
    member = lab.integration.actor_scope(state.admin, request(state.user, "auth/me"))
    route = Connection(member, uuid4(), provider, state.model.model, mode, base + "/chat/completions", uuid4())
    broker = Broker(mode, [(route, SecretStr(state.model.secret))],
                    local_vllm_port=state.model.server_port if provider == "local-vllm" else None,
                    allowed_bases={base} if provider != "local-vllm" else set())
    expert = presets.publish(state.admin, owner, broker, route, name=provider, context_limit=8192)
    return {"resource_id": str(expert.resource_id), "version": expert.version}, expert, Gateway(broker)


def submit(user, target, status):
    return request(user, "tasks", dict(target, command="submit", message="核对资料"), status,
                   **{"Idempotency-Key": uuid4().hex})


def selection(user, target):
    saved = request(user, "chat/attachments", target | {
        "name": "记录.txt", "mime": "text/plain", "content": base64.b64encode(chat.TEXT.encode()).decode()
    }, 201)
    return target | {"mode": "chat", "draft_id": saved["draft_id"],
                     "attachments": [{"file_id": saved["file_id"], "version": saved["version"]}]}


def check_sources(user, follow, root, *, controlled=False):
    goal = request(user, f"tasks/{root}/goal")
    item = goal["items"][0]
    ref = {k: item[k] for k in ("task_id", "attempt_no", "artifact_id", "version")}
    ref["files"] = [{k: f[k] for k in ("file_id", "version")} for f in item["files"]]
    source = dict(source_root_id=root, source_revision_no=goal["revision_no"], sources=[ref])
    selection = follow | {"instance": {"mode": "new"}}
    plain = request(user, "chat/preview", selection)
    payload = dict(source, command="reopen", message="引用成果", fingerprint=plain["fingerprint"],
                   **{k: follow[k] for k in ("conversation_id", "resource_id", "version")})
    path = f"tasks/{root}/reopen"
    key = {"Idempotency-Key": uuid4().hex}
    preview = selection | {"source": source}
    if controlled:
        review = request(user, "chat/preview", preview)
        assert not review["external_fields"] and review["fingerprint"] == plain["fingerprint"]
        request(user, path, payload, **key)
        print("PASS controlled target accepts original confirmation for selected sources")
        return
    assert request(user, path, payload, 409, **key)["error"]["code"] == "permissions_changed"
    for change in ({"source_revision_no": 2}, {"sources": [ref | {"version": 2}]}):
        error = request(user, "chat/preview", selection | {"source": source | change}, 409)
        assert error["error"]["code"] == "source_changed"
    for change in ({"conversation_id": "999999"}, {"instance": None}):
        assert request(user, "chat/preview", preview | change, 409)["error"]["code"] == "source_changed"
    review = request(user, "chat/preview", preview)
    assert review["external_fields"] == ["instructions", "message", "referenced_results", "referenced_files"]
    result, = review["source"]["sources"]
    assert result["producer"] == item["producer"] and result["tool"] == item["tool"]
    assert result["files"] == item["files"] and result["files"][0]["name"] == "记录.txt"
    assert "inline" not in result
    without = [ref | {"files": []}]
    reduced = request(user, "chat/preview", selection | {"source": source | {"sources": without}})
    assert "referenced_files" not in reduced["external_fields"]
    assert len({plain["fingerprint"], review["fingerprint"], reduced["fingerprint"]}) == 3
    payload["fingerprint"] = review["fingerprint"]
    changed = payload | {"sources": without}
    assert request(user, path, changed, 409, **key)["error"]["code"] == "permissions_changed"
    receipt = request(user, path, payload, **key)
    assert receipt == request(user, path, payload, **key)
    assert request(user, path, changed, 409, **key)["error"]["code"] == "idempotency_conflict"
    empty = payload | {"sources": [], "fingerprint": plain["fingerprint"]}
    request(user, path, empty, **{"Idempotency-Key": uuid4().hex})
    print("PASS named source pins, authorization, file substitution, empty inputs and replay")


def deliver(state, holder, approved):
    receipt = submit(state.user, approved, 200)
    ticket = queue.claim(state.db, holder, queue.scan(state.db, holder), timedelta(seconds=120))
    assert queue.apply(state.db, holder, ticket, "start")

    def reply(self, generation, text, call, stream):
        lab.original_chat(self, generation, chat.ANSWER, None, stream)

    with patch.object(lab.Handler, "chat", reply):
        lab.run(state, ticket)
    return receipt


def check_controlled(state):
    direct, _, state.gateway = publish(state, "local-vllm", state.model.base, "controlled")
    selected = selection(state.user, direct)
    review = request(state.user, "chat/preview", selected)
    approved = selected | {"fingerprint": review["fingerprint"]}
    receipt = deliver(state, lab.dual.slot(state.admin), approved)
    follow = direct | {"mode": "chat", "conversation_id": receipt["conversation_id"]}
    check_sources(state.user, follow, receipt["root_id"], controlled=True)


def exercise(state):
    user = state.user
    preset = state.expert
    ref = {"resource_id": str(preset.resource_id), "version": preset.version}
    item = next(t for t in request(user, "chat/targets")["items"] if t["resource_id"] == ref["resource_id"])
    preview = request(user, "chat/preview", ref | {"mode": "chat"})
    print("preset", item["permissions"], "preview", preview["external_fields"], flush=True)
    assert item["permissions"]["external_targets"] and "fingerprint" not in item
    assert preview["permissions"] == item["permissions"]
    assert preview["external_tools"] == ["MCP · 127.0.0.1"]
    assert "authorized_mcp_arguments" in preview["external_fields"]

    direct, expert, state.gateway = publish(state, "local-vllm", state.model.base)
    _, rid = bind(user, {"origin": "preset", "id": str(expert.model_id), "version": expert.model_version})
    personal = {"resource_id": str(rid), "version": 1}
    unknown, _, _ = publish(state, "unlisted", "https://unlisted.invalid/v1")
    items = {t["resource_id"]: t for t in request(user, "chat/targets")["items"]}
    assert items[unknown["resource_id"]]["service_unknown"]
    assert "fingerprint" not in items[unknown["resource_id"]]
    assert request(user, "chat/preview", unknown, 409)["error"]["code"] == "model_service_unknown"
    assert submit(user, unknown, 409)["error"]["code"] == "model_service_unknown"
    holder = lab.dual.slot(state.admin)
    state.model.book.clear()
    service = ["模型服务 · 本地验证 · " + state.model.model]
    for target in (personal, direct):
        item = items[target["resource_id"]]
        assert item["model_services"] == item["permissions"]["recipients"] == service
        assert item["permissions"]["external_targets"] == service
        assert "fingerprint" not in item and not item["external_tools"]
        assert submit(user, target, 409)["error"]["code"] == "permissions_changed"
        plain = request(user, "chat/preview", target | {"mode": "chat"})
        assert plain["external_fields"] == ["instructions", "message"]
        selected = selection(user, target)
        review = request(user, "chat/preview", selected)
        assert review["model_services"] == service and not review["external_tools"]
        assert review["external_fields"] == ["instructions", "message", "attachments"]
        assert review["fingerprint"] != plain["fingerprint"]
        assert state.model.secret not in str(review) and state.model.base not in str(review)
        submit(user, selected | {"fingerprint": plain["fingerprint"]}, 409)
    submit(user, personal | {"mode": "chat", "fingerprint": plain["fingerprint"]}, 409)
    assert not state.model.book and not request(user, "files")["items"]
    receipt = deliver(state, holder, selected | {"fingerprint": review["fingerprint"]})
    assert len(state.model.book) == 1 and chat.TEXT in str(state.model.book[0]["body"])
    file, = request(user, "files")["items"]
    path = "files/" + file["root_id"] + "/" + file["file_id"]
    request(user, path, {"expected_version": 1, "text": "新版"})
    latest, delivered = request(user, path)["versions"]
    assert delivered["model_services"] == service and not latest["model_services"]
    follow = direct | {"mode": "chat", "conversation_id": receipt["conversation_id"]}
    history = request(user, "chat/preview", follow)
    assert history["history"]["rounds"] == [[receipt["root_id"], 1]]
    assert "conversation_history" in history["external_fields"]
    fresh = request(user, "chat/preview", follow | {"instance": {"mode": "new"}})
    assert fresh["history"] is None and "conversation_history" not in fresh["external_fields"]
    approved = follow | {"fingerprint": history["fingerprint"]}
    next_task = submit(user, approved, 200)
    snapshot = request(user, "tasks/" + next_task["root_id"])
    assert snapshot["instance_id"] == history["history"]["instance_id"]
    assert submit(user, approved, 409)["error"]["code"] == "permissions_changed"
    check_sources(user, follow, receipt["root_id"])
    assert len(state.model.book) == 1
    print("PASS release, tool, attachment, confirmation, file history, conversation history")


if __name__ == "__main__":
    with environment() as state:
        exercise(state)
    with environment() as state:
        check_controlled(state)
