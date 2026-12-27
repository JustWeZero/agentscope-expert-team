"""Observe both validation requests, actual read count and provider receipts."""

import asyncio
import json
from statistics import median
from unittest.mock import patch
from uuid import uuid4

from baseline import SCOPE, emit, environment
from peer import ARGS, TEXT, peer
from pydantic import SecretStr

from app.models import protocol
from app.models.broker import PATHS, Broker, Connection
from app.models.gateway import Gateway
from contracts.models import Blocked


def projection(s, result, posts):
    first, second = [entry["body"] for entry in posts]
    assert result["request_ids"] == [p["client"] for p in posts]
    assert result["provider_request_ids"] == [p["provider"] for p in posts]
    assert result["generation_ids"] == [p["generation"] for p in posts]
    assert len(set(result["request_ids"])) == len(set(result["provider_request_ids"])) == 2
    assert result["number"] == result["answer"] and len(result["answer"]) == 8
    assert result["number"] not in json.dumps(first)
    assert first["tools"] == second["tools"] and len(first["tools"]) == 1
    assert first["temperature"] == second["temperature"] == 0.4
    assert all(p["path"] == "/v1" + PATHS[result["protocol"]] for p in posts)
    call = result["call_id"]
    assert call == "call_" + posts[0]["provider"]
    if result["protocol"] == "chat":
        assert first["max_tokens"] == 128 and first["reasoning_effort"] == "low"
        assert "input" not in first
        assert first["tools"][0]["type"] == "function"
        tool = first["tools"][0]["function"]
        assert second["messages"][:-2] == first["messages"]
        reply, feedback = second["messages"][-2:]
        assert reply["content"] == TEXT and reply["role"] == "assistant"
        assert reply["tool_calls"] == [{
            "id": call, "type": "function",
            "function": {"name": "read_record", "arguments": ARGS},
        }]
        assert feedback["role"] == "tool" and feedback["tool_call_id"] == call
        assert json.loads(feedback["content"]) == {"value": result["number"]}
    else:
        assert first["max_output_tokens"] == 128 and first["reasoning"] == {"effort": "low"}
        assert not ({"messages", "stream_options", "previous_response_id"} & first.keys())
        assert first["store"] is second["store"] is False
        tool = first["tools"][0]
        assert tool["type"] == "function" and "function" not in tool
        assert second["input"][:-3] == first["input"]
        reply, invocation, feedback = second["input"][-3:]
        assert reply == {"role": "assistant", "content": TEXT}
        assert invocation == {
            "type": "function_call", "call_id": call, "name": "read_record", "arguments": ARGS,
        }
        assert feedback["type"] == "function_call_output" and feedback["call_id"] == call
        assert json.loads(feedback["output"]) == {"value": result["number"]}
    assert tool["name"] == "read_record" and tool["description"]
    assert tool["parameters"]["required"] == ["object_id", "field"]
    assert not tool["parameters"]["additionalProperties"]
    assert s.secret not in json.dumps([first, second, result])


async def exercise(s, route, scenario="ok", expected=None, reads=1):
    s.scenario = scenario
    audit, destinations = [], []

    async def resolve(r, headers):
        destinations.append(r.endpoint)
        return r.endpoint, {}

    broker = Broker(route.mode, [(route, SecretStr(s.secret))])
    gateway = Gateway(broker, resolver=resolve, audit=lambda *args: audit.append(args))
    start = len(s.book)
    result = None
    with patch.object(protocol, "read_number", wraps=protocol.read_number) as lookup:
        try:
            result = await protocol.verify(gateway, route, recheck=lambda: None)
            assert expected is None
        except Blocked as exc:
            assert exc.code == expected, (scenario, expected, exc.code)
        assert lookup.call_count == reads
    posts = s.book[start:]
    assert len(posts) == reads + 1 and len(destinations) == len(posts)
    assert [p["provider"] for p in posts] == [r[3] for r in audit if r[0] == "response"]
    if result:
        projection(s, result, posts)
    emit("verify", protocol=route.protocol, stream=route.stream, scenario=scenario,
         outcome=expected or "completed", query_count=reads, posts=posts, result=result)
    return result


async def main():
    environment()
    with peer() as s:
        for mode in ("chat", "responses"):
            for stream in (True, False):
                route = Connection(
                    SCOPE, uuid4(), "fixture", s.model, "controlled", s.base + PATHS[mode],
                    uuid4(), stream, False, mode, temperature=0.4, max_output_tokens=128, effort="low",
                )
                samples = [await exercise(s, route) for _ in range(5)]
                for i in (0, 1):
                    values = [r["first_ms"][i] for r in samples]
                    emit("summary", protocol=mode, stream=stream, request=i + 1,
                         first_ms=[min(values), median(values), max(values)])
                for scenario, expected in (
                    ("length", "length"), ("tamper", "invalid_tool"),
                    ("partial", "invalid_stream"), ("secret", "sensitive_response"),
                ):
                    await exercise(s, route, scenario, expected, 0)
                await exercise(s, route, "feedback", "upstream_unknown")
                await exercise(s, route, "wrong_answer", "invalid_tool")
                if mode == "responses":
                    await exercise(s, route, "bad_usage", "invalid_usage", 0)
                if stream:
                    await exercise(s, route, "missing", "missing_terminal", 0)
                    await exercise(s, route, "mixed", "mixed_generation", 0)
                    error = "invalid_identifier" if mode == "responses" else "invalid_tool"
                    await exercise(s, route, "wrong_id", error, 0)
                    if mode == "responses":
                        await exercise(s, route, "wrong_call", "invalid_tool", 0)
                        await exercise(s, route, "final_mismatch", "incomplete", 0)
        emit("PASS", upstream_requests=len(s.book))


if __name__ == "__main__":
    assert __debug__
    asyncio.run(main())
