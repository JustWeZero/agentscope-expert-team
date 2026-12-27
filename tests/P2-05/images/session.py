"""Run real attachment uploads, bound Chat and Responses tasks, and a clean next turn."""

import base64
import json
import os
import sys
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/e2e/p1/personal")]
import scenario as lab
from bindings import bind, publish_model, request

from app.models.broker import Broker
from app.models.gateway import Gateway
from app.scheduler import queue

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
PHOTO = "data:image/png;base64," + PNG
ATTACH = "chat/attachments"
TEXT = "附件专用标记 " + uuid4().hex
MESSAGE = "核对两个附件。"
ANSWER = "已核对"
original_responses = lab.Handler.send_responses


def upload(target):
    return target | {"name": "图.png", "mime": "image/png", "content": PNG}


def active(state, protocol, enabled):
    state.model.model = protocol + ("-vision" if enabled else "-text")
    model = publish_model(state.user, state.model, "models", protocol, enabled)
    _, rid = bind(state.user, model)
    (item,) = [
        r
        for r in request(state.user, "chat/targets")["items"]
        if r["resource_id"] == str(rid)
    ]
    assert (
        item["images"] == enabled
        and ("图像" in item["permissions"]["modalities"]) == enabled
    )
    state.model.book.clear()
    state.model.tokenizations.clear()
    return {"resource_id": str(rid), "version": 1}, model


def attach(user, target):
    image = request(user, ATTACH, upload(target), 201)
    draft = image["draft_id"]
    doc = request(
        user,
        ATTACH,
        target
        | {
            "draft_id": draft,
            "name": "记录.txt",
            "mime": "text/plain",
            "content": base64.b64encode(TEXT.encode()).decode(),
        },
        201,
    )
    assert doc["draft_id"] == draft
    return target | {
        "mode": "chat",
        "draft_id": draft,
        "attachments": [
            {"file_id": f["file_id"], "version": f["version"]} for f in (image, doc)
        ],
    }


def command(user, selection, message=MESSAGE):
    review = request(user, "chat/preview", selection)
    return selection | {
        "fingerprint": review["fingerprint"],
        "command": "submit",
        "message": message,
    }


def run(state, body):
    user = state.user
    holder = lab.dual.slot(state.admin)
    key = {"Idempotency-Key": uuid4().hex, "Connection": "close"}
    receipt = request(user, "tasks", body, **key)
    assert request(user, "tasks", body, **key) == receipt
    if body.get("attachments"):
        request(
            user, "tasks", body | {"attachments": body["attachments"][::-1]}, 409, **key
        )
    offer = queue.scan(state.db, holder)
    assert offer and offer.message.root_id == receipt["root_id"]
    ticket = queue.claim(state.db, holder, offer, timedelta(seconds=120))
    assert ticket and queue.apply(state.db, holder, ticket, "start")
    lab.run(state, ticket)
    view = request(user, "conversations/" + receipt["conversation_id"])
    assert view["state"] == "done" and view["answer"] == ANSWER
    assert TEXT not in str(view) and PNG not in str(view)
    rows = state.admin.execute(
        """SELECT provider_request_id,outcome FROM model_call WHERE task_id=%s""",
        (int(offer.message.task_id),),
    ).fetchall()
    assert rows == [(state.model.book[-1]["provider"], "completed")]
    return receipt


def exercise(state, protocol):
    target, model = active(state, protocol, True)
    user = state.user
    request(user, ATTACH, upload(target) | {"mime": "image/jpeg"}, 422)
    selected = attach(user, target)
    changed = selected | {"attachments": [selected["attachments"][0] | {"version": 2}]}
    request(user, "chat/preview", changed, 409)
    body = command(user, selected)
    key = {"Idempotency-Key": uuid4().hex}
    for override in ({"model": "wrong"}, {"supports_images": True}):
        request(user, "tasks", body | override, 422, **key)
    with patch.dict(
        os.environ,
        AET_MODEL_TARGETS=json.dumps(
            [{"id": "local-vllm", "label": "本地", "base": state.model.base}]
        ),
    ):
        request(user, "tasks", body, 409, **key)
    assert not state.model.book and not state.model.tokenizations

    def reply(self, generation, _text, _call, stream):
        assert self.authorized()
        send = lab.original_chat if protocol == "chat" else original_responses
        send(self, generation, ANSWER, None, stream)

    with (
        patch.object(lab.Handler, "chat", reply),
        patch.object(lab.Handler, "send_responses", reply),
    ):
        first = run(state, body)
        assert len(state.model.book) == 1
        event = state.model.book[0]
        assert event["protocol"] == protocol
        messages = event["body"]["messages" if protocol == "chat" else "input"]
        assert messages[-1]["role"] == "user"
        text, photo = messages[-1]["content"]
        assert TEXT in text["text"] and "记录.txt" in text["text"]
        if protocol == "chat":
            assert photo == {"type": "image_url", "image_url": {"url": PHOTO}}
        else:
            assert photo == {"type": "input_image", "image_url": PHOTO}
        assert state.model.tokenizations and all(
            TEXT in str(t) and PNG in str(t) for t in state.model.tokenizations
        )
        state.model.tokenizations.clear()
        follow = target | {"conversation_id": first["conversation_id"], "mode": "chat"}
        second = run(state, command(user, follow, "继续"))
        assert (
            second["conversation_id"] == first["conversation_id"]
            and second["root_id"] != first["root_id"]
        )
        assert len(state.model.book) == 2
        history = str([state.model.book[-1]["body"], state.model.tokenizations])
        assert MESSAGE in history and PNG not in history and TEXT not in history

    from app.conversations import files

    storage = files.store()
    keys = {
        row[0]
        for row in state.admin.execute(
            "SELECT object_key FROM input_file WHERE draft_id=%s",
            (int(selected["draft_id"]),),
        )
    }
    assert len(keys) == 2
    for obj in keys:
        storage.client.head_object(Bucket=storage.bucket, Key=obj)
    path = "conversations/" + first["conversation_id"]
    removed = user.delete(path)
    assert removed.status_code == 204, removed.status_code
    assert user.get(path).status_code == 404
    left = storage.client.list_objects_v2(Bucket=storage.bucket, Prefix="inputs/v1/")
    assert keys.isdisjoint(row["Key"] for row in left.get("Contents", []))
    assert state.admin.execute("SELECT count(*) FROM input_disposal").fetchone() == (0,)
    lab.emit("purge", protocol=protocol, objects_removed=len(keys))
    next_task = command(user, attach(user, target))
    request(user, "models/" + model["id"] + "/disable", {"version": model["version"]})
    request(user, "tasks", next_task, 409, **key)
    assert len(state.model.book) == 2
    lab.emit(
        "delivered",
        protocol=protocol,
        posts=2,
        roots=[first["root_id"], second["root_id"]],
        image=True,
        document=True,
        followup_included_files=False,
        disabled_posts=0,
    )


def main():
    with lab.fixture() as state:
        service = state.model
        target = {
            "id": lab.TARGET,
            "label": "受控回环",
            "base": service.base,
            "image_models": ["chat-vision", "responses-vision"],
        }
        with (
            patch.dict(
                os.environ,
                AET_FILES_ENDPOINT=os.environ["TEST_URL"],
                AET_FILES_BUCKET=os.environ["TEST_P112_BUCKET"],
                AET_FILES_ACCESS_KEY=os.environ["RUSTFS_ACCESS_KEY"],
                AET_FILES_SECRET_KEY=os.environ["RUSTFS_SECRET_KEY"],
                AET_MODEL_TARGETS=json.dumps([target]),
            ),
            patch.object(lab.Handler, "chat", lab.original_chat),
        ):
            state.gateway = Gateway(Broker("live", []))
            text_only, _ = active(state, "chat", False)
            result = request(state.user, ATTACH, upload(text_only), 409)
            assert "unsupported_image" in str(result)
            assert not service.book and not service.tokenizations
            lab.emit("unsupported", status=409, posts=0)
            for protocol in ("chat", "responses"):
                exercise(state, protocol)
    lab.emit("PASS")


if __name__ == "__main__":
    main()
