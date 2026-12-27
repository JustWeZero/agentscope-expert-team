"""Measure the pre-existing direct Chat Completions transport on synthetic data."""

import asyncio
import hashlib
import json
import platform
import secrets
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from time import perf_counter
from types import SimpleNamespace
from uuid import uuid4

from pydantic import SecretStr

from peer import ARGS, TEXT, peer

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))

from app.models.broker import Broker, Connection
from app.models.gateway import Gateway, Result, assistant_message
from app.storage import Scope
from contracts.models import Blocked, Prompt
from contracts.tools import ReadTool

EXPERT = SimpleNamespace(instructions="Use the tool once and return only its number.")
TOOL = ReadTool(
    name="read_record", description="读取指定记录的一个字段。",
    object_id="lab", fields=("short",),
)
MESSAGE = "请查询 lab 的 short 字段并只回答八位编号。"
SCOPE = Scope(1, 1, 1, 1)


def emit(case, **details):
    print(json.dumps({"utc": datetime.now(UTC).isoformat(), "case": case, **details},
                     ensure_ascii=False, default=str), flush=True)


def environment():
    files = [*HERE.glob("*.py"), *ROOT.glob("app/models/*.py"), *ROOT.glob("contracts/models/*.py")]
    emit("environment", head=subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True,
    ).strip(), platform=platform.platform(), python=platform.python_version(), concurrency=1,
         hashes={p.relative_to(ROOT).as_posix(): hashlib.sha256(
             p.read_bytes().replace(b"\r\n", b"\n")
         ).hexdigest() for p in files})


async def probe(s, route):
    broker = Broker("controlled", [(route, SecretStr(s.secret))])
    gateway = Gateway(broker)
    start = len(s.book)
    stats = []
    deltas = []

    async def send(prompt):
        result = Result("controlled", request_id=uuid4())
        before = perf_counter()
        try:
            return await gateway._request(
                route, EXPERT, prompt, result,
                lambda chunk: deltas.append(chunk.content[0].text),
                lambda: 1000 * (perf_counter() - before), lambda: None, lambda _: None,
            )
        finally:
            stats.append({
                "request": str(result.request_id), "provider": result.provider_request_id,
                "first_ms": result.first_ms, "total_ms": 1000 * (perf_counter() - before),
                "provider_ms": result.provider_ms,
            })

    initial = Prompt(step_no=1, request_no=1, purpose="initial", message=MESSAGE, tools=(TOOL.declaration(),))
    queries = 0
    outcome = "completed"
    try:
        first = await send(initial)
        message = assistant_message(first.content)
        assert message["content"] == TEXT
        call, = message["tool_calls"]
        assert call["function"]["name"] == TOOL.name and call["function"]["arguments"] == ARGS
        queries += 1
        number = str(secrets.randbelow(90_000_000) + 10_000_000)
        result = {"role": "tool", "tool_call_id": call["id"], "content": json.dumps({"value": number})}
        final = await send(Prompt(
            step_no=3, request_no=2, purpose="continuation", message=MESSAGE,
            tools=initial.tools, exchanges=[message, result],
        ))
        assert final.is_last and assistant_message(final.content)["content"] == number
        if route.stream:
            assert "".join(deltas) == TEXT + number
    except Blocked as exc:
        outcome = exc.code
    posts = s.book[start:]
    assert [r["provider"] for r in stats] == [p["provider"] for p in posts]
    assert [r["request"] for r in stats] == [p["client"] for p in posts]
    assert posts[0]["body"]["tools"] == [TOOL.declaration()]
    if queries:
        assert posts[1]["body"]["messages"][-2:] == [message, result]
    emit("chat", stream=route.stream, scenario=s.scenario, queries=queries, outcome=outcome,
         posts=len(posts), timing=stats)
    return outcome, queries, stats


async def main():
    environment()
    with peer() as s:
        for stream in (True, False):
            route = Connection(SCOPE, uuid4(), "fixture", s.model, "controlled",
                               s.base + "/chat/completions", uuid4(), stream, False)
            samples = []
            s.scenario = "ok"
            for _ in range(5):
                outcome, queries, timings = await probe(s, route)
                assert outcome == "completed" and queries == 1 and len(timings) == 2
                samples.append(timings)
            for index in (0, 1):
                first = [sample[index]["first_ms"] for sample in samples]
                emit("summary", stream=stream, request=index + 1,
                     first_ms=[min(first), median(first), max(first)])
            cases = {"length": "length", "feedback": "upstream_unknown"}
            if stream:
                cases.update(mixed="mixed_generation", wrong_id="invalid_tool", missing="missing_terminal")
            for scenario, expected in cases.items():
                s.scenario = scenario
                outcome, queries, timings = await probe(s, route)
                assert outcome == expected and queries == int(scenario == "feedback")
                assert len(timings) == queries + 1
        emit("PASS", upstream_requests=len(s.book))


if __name__ == "__main__":
    assert __debug__
    asyncio.run(main())
