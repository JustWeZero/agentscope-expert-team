import asyncio
import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import pytest
from pydantic import SecretStr

from app.models import protocol
from app.models.broker import PATHS, Broker, Connection, model_endpoint
from app.models.gateway import Gateway, chat_payload, prompt_size
from app.storage import Scope
from contracts.models import Blocked, Prompt
from peer import ARGS, peer

CHAT = Connection(
    Scope(4, 2, 2, 1), UUID(int=10), "fixture", "example", "live",
    "https://models.example.org/v1/chat/completions", UUID(int=11),
)
SECRET = SecretStr("only-for-tests")


@pytest.mark.parametrize("extras", [[], [True, False], [False, False]])
def test_old_binding(extras):
    stream, usage = extras or [True, True]
    route = replace(CHAT, stream=stream, include_usage=usage)
    legacy = [4, str(UUID(int=10)), "live", CHAT.endpoint, "fixture", "example", str(UUID(int=11)), *extras]
    assert route.fingerprint() == hashlib.sha256(json.dumps(legacy, separators=(",", ":")).encode()).digest()
    for option in ({"temperature": 0}, {"max_output_tokens": 10}, {"effort": "off"}):
        assert replace(route, **option).fingerprint() != route.fingerprint()


@pytest.mark.parametrize("protocol", ["chat", "responses"])
def test_allow_list(protocol):
    endpoint = model_endpoint("https://inference/v1", protocol)
    route = replace(CHAT, endpoint=endpoint, protocol=protocol, include_usage=False)
    with pytest.raises(ValueError):
        Broker("live", [(route, SECRET)], allowed_bases={"https://other/v1"})
    Broker("live", [(route, SECRET)], allowed_bases={"https://inference/v1"})
    local = replace(route, provider="local-vllm",
                    endpoint=endpoint.replace("https://inference", "http://127.0.0.1:8001"))
    Broker("live", [(local, SECRET)], local_vllm_port=8001)
    with pytest.raises(ValueError):
        Broker("live", [(local, SECRET)], local_vllm_port=8002)
    with pytest.raises(ValueError):
        replace(route, protocol="chat" if protocol == "responses" else "responses")


@pytest.mark.parametrize("fields", [
    {"protocol": "invalid"}, {"effort": "invalid"}, {"temperature": float("nan")},
    {"temperature": -0.1}, {"temperature": 2.1}, {"temperature": True},
    {"max_output_tokens": 0}, {"max_output_tokens": False}, {"max_output_tokens": 2**31},
    {"endpoint": "https://127.0.0.1/chat/completions"},
])
def test_invalid_route(fields):
    with pytest.raises(ValueError):
        replace(CHAT, **fields)


def local(s, mode):
    route = replace(
        CHAT, protocol=mode, include_usage=False, model=s.model, provider="local-vllm",
        endpoint=s.base + PATHS[mode], effort="off",
    )
    broker = Broker("live", [(route, SecretStr(s.secret))], local_vllm_port=s.server_port)
    return broker, route


@pytest.mark.parametrize("mode", ["chat", "responses"])
def test_tokenization(mode):
    with peer() as s:
        broker, route = local(s, mode)
        expert = SimpleNamespace(instructions="Test only")
        call = {"type": "function", "id": "call_a", "function": {"name": "read_record", "arguments": ARGS}}
        reply = {"role": "assistant", "content": "checking", "tool_calls": [call]}
        result = {"role": "tool", "tool_call_id": "call_a", "content": "found"}
        tool = protocol.TOOL.declaration()
        prompt = Prompt(
            message="Read", step_no=3, request_no=2, purpose="continuation",
            tools=[tool], exchanges=[reply, result],
        )
        assert asyncio.run(prompt_size(broker, route, expert, prompt, 8192)) == 512
        assert s.tokenizations == [{
            "model": s.model, "chat_template_kwargs": {"enable_thinking": False},
            "tools": [tool], "messages": [
                {"role": "system", "content": "Test only"},
                {"role": "user", "content": "Read"}, reply, result,
            ],
        }]
        assert s.book == []
        payload = chat_payload(route, expert, prompt)
        if mode == "responses":
            assert payload["reasoning"] == {"effort": "none"}
            assert payload["input"][-2]["arguments"] == ARGS
            assert payload["input"][-1]["call_id"] == "call_a"
        else:
            assert payload["chat_template_kwargs"] == {"enable_thinking": False}
            assert payload["messages"] == s.tokenizations[0]["messages"]


@pytest.mark.parametrize("mode", ["chat", "responses"])
def test_revocation_and_unknown_submission(mode):
    with peer() as s, patch.object(protocol, "read_number", wraps=protocol.read_number) as reads:
        broker, route = local(s, mode)

        def recheck():
            if s.book:
                raise Blocked("forbidden")

        with pytest.raises(Blocked, match="forbidden"):
            asyncio.run(protocol.verify(Gateway(broker), route, recheck=recheck))
        assert len(s.book) == 1 and reads.call_count == 0
        s.scenario, s.delay = "slow", 0.6
        with pytest.raises(Blocked, match="timeout"):
            asyncio.run(protocol.verify(Gateway(broker, timeout=0.3), route, recheck=lambda: None))
        assert len(s.book) == 2 and reads.call_count == 0
