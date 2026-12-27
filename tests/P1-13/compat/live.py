"""Exercise the authorized local vLLM route with a real binding and request ledger."""

import argparse
import asyncio
import json
import runpy
import sys
from pathlib import Path
from unittest.mock import patch

import httpx

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[2]), str(HERE.parent)]
from lab13 import connect_model, emit

from app.catalog.presets import publish
from app.models.gateway import Gateway
from app.models.stream import Stream
from deploy.dev.first_run import validate_local_model

fixture = runpy.run_path(str(HERE.parents[1] / "P1-11/lab.py"))
TOOL = {
    "type": "function",
    "function": {
        "name": "lookup",
        "description": "Get current weather in a city.",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}


async def exercise(case, database):
    admin, _, db = database
    stream = case != "json"
    scope = fixture["MEMBER"]
    broker, route = connect_model(scope, "live", stream=stream)
    expert = publish(admin, fixture["ADMIN"], broker, route)
    ticket = fixture["start"](*database, scope, expert)
    records, fragments, deltas = [], [], []
    gateway = Gateway(broker, timeout=100, audit=lambda *row: records.append(row))
    message = "只回答一句中文，杭州西湖位于哪里？"
    if case == "tools":
        message = "Call lookup once for the weather in Hangzhou. Use exactly Hangzhou for city."
    prompt = fixture["probe"](admin, ticket, 1, message)
    send = httpx.AsyncClient.stream
    parse = Stream._tool

    def observe(client, method, url, **options):
        assert method == "POST" and url == route.endpoint
        body = options["json"]
        if case == "tools":
            body["tools"] = [TOOL]
        emit(
            "outbound",
            model=body["model"],
            path="/v1/chat/completions",
            fields=sorted(body),
        )
        return send(client, method, url, **options)

    def tool(parser, value):
        fragments.append(len(value["function"].get("arguments") or ""))
        return parse(parser, value)

    with (
        patch.object(httpx.AsyncClient, "stream", observe),
        patch.object(Stream, "_tool", tool),
    ):
        result = await gateway.call(
            db, *ticket, prompt, lambda d: deltas.append(d.content[0].text)
        )
        duplicate = await gateway.call(db, *ticket, prompt, lambda _: None)
    rows = admin.execute(
        """SELECT mode,request_id,provider_request_id,generation_id,outcome,input_tokens,output_tokens
           FROM model_call WHERE request_id=%s""",
        (result.request_id,),
    ).fetchall()
    emit(
        case,
        outcome=result.outcome,
        ledger=rows,
        records=records,
        repeat=duplicate.outcome,
        delta_chars=list(map(len, deltas)),
        argument_chars=fragments,
        first_ms=result.first_ms,
        provider_ms=result.provider_ms,
        elapsed_ms=result.elapsed_ms,
    )
    assert len(rows) == 1 and rows[0][:5] == (
        "live",
        result.request_id,
        result.provider_request_id,
        result.generation_id,
        "completed",
    )
    assert min(rows[0][-2:]) > 0 and result.response.is_last
    assert duplicate.request_id == result.request_id and duplicate.response is None
    assert duplicate.outcome == "already_registered" and [r[0] for r in records] == [
        "post",
        "response",
    ]
    assert records[-1][2] == 200 and result.generation_id
    if case == "tools":
        blocks = [v for v in result.response.content if v.type == "tool_call"]
        assert len(blocks) == 1 and blocks[0].name == "lookup"
        assert json.loads(blocks[0].input) == {"city": "Hangzhou"}
        emit(
            "parsed",
            name=blocks[0].name,
            argument="Hangzhou",
            fragments=len(fragments),
            executed=0,
        )
    else:
        text = result.response.content[0].text
        assert text.strip() and ("".join(deltas) == text if stream else not deltas)
        emit("answer", text=text)


async def run(cases):
    validate_local_model()
    emit("models", unauthenticated=401, authorized="Qwen3.5-9B")
    with fixture["lab"]() as database:
        for case in cases:
            await exercise(case, database)
    emit("PASS", cases=cases, shutdown=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("cases", nargs="+", choices=["json", "sse", "tools"])
    asyncio.run(run(parser.parse_args().cases))
