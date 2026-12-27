"""Check actual Chat/Responses image requests, local tokenization and rejection before I/O."""

import asyncio
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import SecretStr, ValidationError

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-20/protocol")]
from peer import peer

from app.models import protocol
from app.models.broker import PATHS, Broker, Connection
from app.models.gateway import Gateway, Result, chat_payload, prompt_size
from app.storage import Scope
from contracts.models import Blocked, Prompt

IMAGE = protocol.IMAGE_PROBE
EXPERT = SimpleNamespace(instructions="检查附件")
SCOPE = Scope(1, 1, 1, 1)
TEXT = "附件中的内容"
DOCS = (("说明.txt", TEXT),)


def route_for(server, mode, stream=True, *, images=True):
    route = Connection(
        SCOPE,
        uuid4(),
        "local-vllm",
        server.model,
        "live",
        server.base + PATHS[mode],
        uuid4(),
        stream=stream,
        include_usage=stream and mode == "chat",
        protocol=mode,
        supports_images=images,
    )
    broker = Broker(
        "live", [(route, SecretStr(server.secret))], local_vllm_port=server.server_port
    )
    return Gateway(broker), route


def prompt(**changes):
    values = {"message": "读图", "step_no": 1, "request_no": 1, "purpose": "initial"}
    return Prompt(**(values | changes))


def send(gateway, route, message):
    result = Result("live", request_id=uuid4())
    return asyncio.run(
        gateway._request(
            route,
            EXPERT,
            message,
            result,
            lambda _: None,
            lambda: 0,
            lambda: None,
            lambda _: None,
        )
    )


@pytest.mark.parametrize("mode", ["chat", "responses"])
@pytest.mark.parametrize("stream", [True, False])
def test_wire(mode, stream):
    with peer() as service:
        gateway, route = route_for(service, mode, stream)
        proof = asyncio.run(
            protocol.verify(gateway, route, recheck=lambda: None, context_limit=8192)
        )
        assert len(service.book) == 2 and proof["number"] == proof["answer"]
        field = "messages" if mode == "chat" else "input"
        image = (
            {"type": "image_url", "image_url": {"url": IMAGE}}
            if mode == "chat"
            else {"type": "input_image", "image_url": IMAGE}
        )
        for request in service.book:
            assert request["body"][field][1]["content"][1] == image
        assert (
            service.tokenizations[0]["messages"][1]["content"][1]["image_url"]["url"]
            == IMAGE
        )
        current = prompt(
            images=(IMAGE,), documents=DOCS, history=(("上轮问题", "上轮回答"),)
        )
        assert (
            asyncio.run(prompt_size(gateway.broker, route, EXPERT, current, 8192))
            == 512
        )
        send(gateway, route, current)
        messages = service.book[2]["body"][field]
        assert messages[1:3] == [
            {"role": "user", "content": "上轮问题"},
            {"role": "assistant", "content": "上轮回答"},
        ]
        assert messages[3]["role"] == "user"
        text, received = messages[3]["content"]
        assert received == image
        assert text["type"] == ("text" if mode == "chat" else "input_text")
        assert TEXT in text["text"] and "说明.txt" in text["text"]
        assert TEXT not in str(messages[:3]) and IMAGE not in str(messages[:3])
        assert TEXT in str(service.tokenizations[-1])
        assert len(service.book) == 3


@pytest.mark.parametrize("mode", ["chat", "responses"])
def test_unsupported(mode):
    with peer() as server:
        gateway, route = route_for(server, mode, images=False)
        supplied = prompt(images=(IMAGE,), documents=DOCS)
        assert route.fingerprint() != replace(route, supports_images=True).fingerprint()
        with pytest.raises(Blocked, match="unsupported_image"):
            asyncio.run(prompt_size(gateway.broker, route, EXPERT, supplied, 8192))
        with pytest.raises(Blocked, match="unsupported_image"):
            send(gateway, route, supplied)
        assert not server.tokenizations and not server.book
        body = chat_payload(route, EXPERT, prompt(documents=DOCS))
        assert TEXT in str(body)
        assert TEXT not in str(chat_payload(route, EXPERT, prompt()))


def test_private_attachments():
    current = prompt(images=(IMAGE,), documents=DOCS)
    assert TEXT not in repr(current) + current.model_dump_json()
    assert IMAGE not in repr(current) + current.model_dump_json()
    assert current.input_hash() != prompt(images=(IMAGE,)).input_hash()
    assert current.input_hash() != prompt(documents=DOCS).input_hash()
    assert (
        prompt(message="x").input_hash().hex()
        == "7e71cb17a9431df2d8d4e5e0ed9bcda3d9aa358e9436356ddf4413faf7f93863"
    )
    with pytest.raises(ValidationError):
        prompt(documents=DOCS, purpose="summary")
    for image in (
        "https://not-allowed.invalid/p.png",
        "data:image/svg+xml;base64,AA==",
        "data:image/png;base64,@",
        "data:image/png;base64,",
    ):
        with pytest.raises(ValidationError):
            prompt(images=(image,))
