"""Two model requests and one fixed, read-only query for connection validation."""

import asyncio
import json
import secrets
import socket
from collections.abc import Callable
from time import perf_counter
from uuid import uuid4

import httpx

from app.models.broker import Connection
from app.models.gateway import Gateway, Result, assistant_message, prompt_size
from contracts.models import Blocked, Prompt
from contracts.models.chat import parse_json
from contracts.tools import ReadTool

TOOL = ReadTool(
    name="read_record",
    description="读取指定记录的一个字段，返回该字段的真实内容。",
    object_id="lab",
    fields=("short",),
)
# A fixed 64x64 black RGB PNG. No tenant file is used for capability checks.
IMAGE_PROBE = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJ"
    "AAAAIklEQVR4nO3BAQ0AAADCoPdPbQ8HFAAAAAAAAAAAAAAA8G4wQAABiwCo9wAAAABJRU5ErkJggg=="
)


class Probe:
    instructions = "请只使用声明的只读工具查询一次。收到结果后只回答八位编号。"


def read_number() -> str:
    return str(secrets.randbelow(90_000_000) + 10_000_000)


async def verify(
    gateway: Gateway, route: Connection, *, recheck: Callable[[], None], context_limit: int | None = None
) -> dict:
    requests = []

    async def send(prompt):
        recheck()
        result = Result(route.mode, request_id=uuid4())
        requests.append(result)
        start = perf_counter()
        try:
            async with asyncio.timeout(gateway.timeout):
                response = await gateway._request(
                    route, Probe, prompt, result, lambda _: None,
                    lambda: 1000 * (perf_counter() - start), recheck, lambda _: None,
                )
        except (TimeoutError, httpx.TimeoutException):
            raise Blocked("timeout") from None
        except (httpx.HTTPError, socket.gaierror):
            raise Blocked("transport_unknown") from None
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
            raise Blocked("invalid_stream") from None
        recheck()
        return assistant_message(response.content)

    first = Prompt(
        step_no=1, request_no=1, purpose="initial", tools=(TOOL.declaration(),),
        images=(IMAGE_PROBE,) if route.supports_images else (),
        message="请调用 read_record 查询 object_id 为 lab 的 short 字段。只回答返回的八位数字编号。",
    )
    if context_limit is not None and route.mode == "live" and route.provider == "local-vllm":
        recheck()
        await prompt_size(gateway.broker, route, Probe, first, context_limit)
    message = await send(first)
    calls = message.get("tool_calls", [])
    if len(calls) != 1:
        raise Blocked("invalid_tool")
    call = calls[0]
    function = call["function"]
    if function["name"] != TOOL.name or parse_json(function["arguments"]) != {
        "object_id": TOOL.object_id, "field": TOOL.fields[0],
    }:
        raise Blocked("invalid_tool")
    number = read_number()
    result = {
        "role": "tool", "tool_call_id": call["id"],
        "content": json.dumps({"value": number}, separators=(",", ":")),
    }
    answer = await send(Prompt(
        step_no=3, request_no=2, purpose="continuation", message=first.message,
        images=first.images,
        tools=first.tools, exchanges=(message, result),
    ))
    if answer.get("tool_calls") or answer["content"].strip() != number:
        raise Blocked("invalid_tool")
    return {
        "protocol": route.protocol, "stream": route.stream,
        "request_ids": [str(r.request_id) for r in requests],
        "provider_request_ids": [r.provider_request_id for r in requests],
        "generation_ids": [r.generation_id for r in requests],
        "first_ms": [r.first_ms for r in requests],
        "call_id": call["id"], "number": number, "answer": answer["content"].strip(),
    }
