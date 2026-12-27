"""Isolated Chat Completions and window tests. All responses are synthetic."""

import asyncio
import json
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from agentscope.message import TextBlock
from pydantic import SecretStr, ValidationError

from app.context import prepare
from app.models.gateway import (
    Gateway,
    Result,
    assistant_hash,
    assistant_message,
    chat_payload,
    prompt_size,
    response_hash,
)
from contracts.models import Blocked, Prompt

ROUTE = SimpleNamespace(
    model="test",
    provider="controlled",
    mode="controlled",
    endpoint="http://127.0.0.1:12345/v1/chat/completions",
    stream=True,
    include_usage=True,
)
EXPERT = SimpleNamespace(instructions="Use approved resources only.")
BROKER = SimpleNamespace(authorize=lambda _: SecretStr("test-credential"), tls=True)
TOOL = {
    "type": "function",
    "function": {
        "name": "lookup",
        "description": "Lookup by reference",
        "parameters": {
            "type": "object",
            "properties": {"ref": {"type": "string"}},
            "required": ["ref"],
            "additionalProperties": False,
        },
    },
}
CALL = {
    "id": "call_A",
    "type": "function",
    "function": {"name": "lookup", "arguments": '{ "ref" : "一" }'},
}
ASSISTANT = {"role": "assistant", "content": "查询中", "tool_calls": [CALL]}
RESULT = {"role": "tool", "tool_call_id": CALL["id"], "content": "ok"}
INITIAL = Prompt(
    purpose="initial", step_no=1, request_no=1, message="查一下", tools=[TOOL]
)


def continuation(exchanges=(ASSISTANT, RESULT), **options):
    return Prompt(
        purpose="continuation",
        step_no=3,
        request_no=2,
        message=INITIAL.message,
        tools=[TOOL],
        exchanges=exchanges,
        **options,
    )


def test_request():
    first = chat_payload(ROUTE, EXPERT, INITIAL)
    prompt = continuation()
    second = chat_payload(ROUTE, EXPERT, prompt)
    assert first["tools"] == second["tools"] == [TOOL]
    assert second["messages"] == first["messages"] + [ASSISTANT, RESULT]
    assert (
        prompt.input_hash()
        != continuation([ASSISTANT, dict(RESULT, content="changed")]).input_hash()
    )
    assert prompt.input_hash() != prompt.model_copy(update={"tools": ()}).input_hash()
    assert assistant_hash(ASSISTANT) != assistant_hash(dict(ASSISTANT, content=None))
    assert assistant_hash(ASSISTANT) != sha256(ASSISTANT["content"].encode()).digest()
    assert response_hash([TextBlock(text="a")]) == sha256(b"a").digest()
    old = Prompt(purpose="initial", step_no=1, request_no=1, message="x")
    assert "tools" not in chat_payload(ROUTE, EXPERT, old)
    assert old.input_hash().hex() == (
        "7e71cb17a9431df2d8d4e5e0ed9bcda3d9aa358e9436356ddf4413faf7f93863"
    )


@pytest.mark.parametrize(
    "items",
    [
        [RESULT],
        [ASSISTANT],
        [ASSISTANT, dict(RESULT, tool_call_id="wrong")],
        [ASSISTANT, RESULT, ASSISTANT, RESULT],
        [ASSISTANT, dict(RESULT, role="user")],
        [ASSISTANT, dict(RESULT, secret="extra")],
        [
            dict(
                ASSISTANT,
                tool_calls=[dict(CALL, function={"name": "other", "arguments": "{}"})],
            ),
            RESULT,
        ],
        [
            dict(ASSISTANT, tool_calls=[CALL, dict(CALL, id="call_B")]),
            dict(RESULT, tool_call_id="call_B"),
            RESULT,
        ],
    ],
)
def test_unpaired_rejected(items):
    with pytest.raises(ValidationError):
        continuation(items)


class Body(httpx.AsyncByteStream):
    def __init__(self, raw):
        self.raw = raw

    async def __aiter__(self):
        for i in range(0, len(self.raw), 7):
            yield self.raw[i : i + 7]


def exercise(case):
    """Exercise the HTTP parser over split UTF-8 bytes, with no network access."""
    route = deepcopy(ROUTE)
    prompt = continuation() if case == "replay" else INITIAL
    route.stream = route.include_usage = case != "json"
    common = {"id": "one", "model": route.model}

    def respond(request):
        assert json.loads(request.content) == chat_payload(route, EXPERT, prompt)
        if case == "json":
            message = {"index": 0, "message": ASSISTANT, "finish_reason": "tool_calls"}
            data = json.dumps(dict(common, choices=[message])).encode()
            content_type = "application/json"
        else:
            content_type = "text/event-stream"

            def frame(delta, finish=None, generation="one"):
                choice = {"index": 0, "delta": delta, "finish_reason": finish}
                row = dict(common, id=generation, choices=[choice])
                return "data: " + json.dumps(row, ensure_ascii=False) + "\r\n\r\n"

            index = 1 if case == "gap" else 0
            args = CALL["function"]["arguments"]
            head = dict(
                CALL, index=index, function=dict(CALL["function"], arguments=args[:4])
            )
            tail = {"index": index, "function": {"arguments": args[4:]}}
            finish = "tool_calls"
            if case == "wrong_id":
                tail["id"] = "call_B"
            elif case == "wrong_name":
                tail["function"]["name"] = "rename"
            elif case == "duplicate_id":
                tail = dict(head, index=1)
            elif case in ("stop", "length", "content_filter"):
                finish = case
            elif case == "partial":
                tail["function"]["arguments"] = ""
            elif case in ("duplicate_key", "overflow"):
                head["function"]["arguments"] = ""
                tail["function"]["arguments"] = (
                    '{"n":1,"n":2}' if case == "duplicate_key" else '{"n":1e999}'
                )
            body = frame({"content": ASSISTANT["content"], "tool_calls": [head]})
            body += frame(
                {"tool_calls": [tail]}, generation="two" if case == "mixed" else "one"
            )
            if case != "missing_finish":
                body += frame({}, finish)
            if case != "missing_done":
                body += "data: [DONE]\r\n\r\n"
            data = body.encode()
        return httpx.Response(
            200, stream=Body(data), headers={"content-type": content_type}
        )

    client = httpx.AsyncClient
    with patch.object(
        httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
    ):
        return asyncio.run(
            Gateway(BROKER)._request(
                route,
                EXPERT,
                prompt,
                Result("controlled", request_id=uuid4()),
                lambda _: None,
                lambda: 1,
                lambda: None,
                lambda _: None,
            )
        )


@pytest.mark.parametrize("case", ["sse", "json"])
def test_mixed_candidate(case):
    reply = exercise(case)
    assert reply.is_last and assistant_message(reply.content) == ASSISTANT
    assert response_hash(reply.content) == assistant_hash(ASSISTANT)
    reply.content[1].input = "{}"
    assert response_hash(reply.content) != assistant_hash(ASSISTANT)


@pytest.mark.parametrize(
    ("case", "outcome"),
    [
        ("gap", "invalid_tool"),
        ("wrong_id", "invalid_tool"),
        ("wrong_name", "invalid_tool"),
        ("duplicate_id", "invalid_tool"),
        ("replay", "invalid_tool"),
        ("mixed", "mixed_generation"),
        ("stop", "incomplete"),
        ("length", "length"),
        ("content_filter", "filtered"),
        ("missing_finish", "missing_finish"),
        ("missing_done", "missing_terminal"),
    ],
)
def test_incomplete(case, outcome):
    with pytest.raises(Blocked, match=outcome):
        exercise(case)


@pytest.mark.parametrize("case", ["partial", "duplicate_key", "overflow"])
def test_invalid_json(case):
    with pytest.raises(ValueError):
        exercise(case)


def test_tokenizer_input():
    route = deepcopy(ROUTE)
    route.provider, route.mode = "local-vllm", "live"
    prompt = continuation(effort="off")

    async def tokenize(url, *, headers, json):
        assert url.endswith("/tokenize")
        request = chat_payload(route, EXPERT, prompt)
        assert json == {
            k: request[k]
            for k in ("messages", "model", "tools", "chat_template_kwargs")
        }
        return httpx.Response(
            200,
            json={"count": 384, "max_model_len": 2048},
            request=httpx.Request("POST", url),
        )

    with patch.object(httpx.AsyncClient, "post", side_effect=tokenize):
        assert asyncio.run(prompt_size(BROKER, route, EXPERT, prompt, 2048)) == 384


def test_summary_keeps_pair():
    history = (("x" * 900, "ok"),)
    initial = INITIAL.model_copy(update={"history": history})
    result = dict(RESULT, content="private-" + "z" * 300)
    prompt = continuation([ASSISTANT, result], history=history)
    summaries = []

    async def measure(p):
        return await prompt_size(BROKER, ROUTE, EXPERT, p, 2048)

    async def summarize(p):
        assert p.compact and not p.tools and not p.exchanges
        assert "private-" not in p.message and CALL["id"] not in p.message
        summaries.append(p)
        return "past"

    assert asyncio.run(prepare(initial, 2048, measure, summarize)) == (initial, 0)
    reduced, cut = asyncio.run(prepare(prompt, 2048, measure, summarize))
    assert cut == len(summaries) == 1
    assert (reduced.step_no, reduced.request_no, reduced.summary) == (4, 3, "past")
    assert not reduced.history
    assert reduced.exchanges == (ASSISTANT, result) and reduced.tools == prompt.tools
    assert prompt.history == history


@pytest.mark.parametrize(
    ("cost", "error", "expected"),
    [
        (800, "summary_failed", "summary_failed"),
        (995, "summary_failed", "context_full"),
        (995, "upstream_unknown", "upstream_unknown"),
    ],
)
def test_failed_summary(cost, error, expected):
    prompt = continuation(history=[("old", "answer")])
    measured = []

    async def measure(p):
        measured.append(p)
        return cost if p.history else 300

    async def failed(_):
        raise Blocked(error)

    with pytest.raises(Blocked, match=expected):
        asyncio.run(prepare(prompt, 1024, measure, failed))
    assert prompt.history == (("old", "answer"),)
    if error == "summary_failed":
        assert measured[-1] == prompt


def test_reserved_output_even_below_soft_threshold():
    async def measure(_):
        return 600

    with pytest.raises(Blocked, match="context_full"):
        asyncio.run(prepare(continuation(effort="high"), 1024, measure, None))
