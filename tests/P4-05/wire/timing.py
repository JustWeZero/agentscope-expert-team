"""Replay identical synthetic SSE traffic against the original transport and the A2A adapter."""

import asyncio
import json
import os
import runpy
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from statistics import median
from time import perf_counter_ns

import httpx2

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from app.connectors.a2a import outbound
from a2a_wire_peer import peer
from test_outbound import BINDINGS, INPUT, TASK, frames

BASE = "30aa41a7efaed8da4eb649bb36ea539e88d35198"


def baseline():
    # The base has no A2A implementation. Only its network transport is comparable.
    source = subprocess.check_output(["git", "show", BASE + ":app/connectors/security/network.py"], cwd=ROOT)
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "network.py"
        path.write_bytes(source)
        return runpy.run_path(str(path))


async def replay(network, service, call):
    method, path, body, _ = call
    site = network["target"](service.endpoint)
    site = replace(site, url=site.url.copy_with(path=path))
    transport = network["Transport"](site, await site.resolve(), service.token)
    headers = {"Accept": "text/event-stream", "Accept-Encoding": "identity",
               "Authorization": "Bearer " + service.token, "A2A-Version": "1.0"}
    async with httpx2.AsyncClient(transport=transport, trust_env=False, timeout=30, headers=headers) as client:
        reply = await client.request(method, site.url, json=body)
        assert reply.status_code == 200
        return reply.content


def distribution(values):
    return dict(median=median(values), low=min(values), high=max(values), samples=values)


async def measure(network, service, binding):
    expected = frames()
    sent = []

    def respond(path, request):
        assert path == ("/agent" if binding == "JSONRPC" else "/agent/message:stream")
        payload = request.get("params", request)
        assert payload["message"]["parts"][0]["text"] == INPUT["text"]
        if binding == "JSONRPC":
            assert request["method"] == "SendStreamingMessage"
            result = [{"jsonrpc": "2.0", "id": request["id"], "result": item} for item in expected]
        else:
            result = expected
        sent.append(len(result))
        return result

    service.respond = respond
    card = await outbound.discover(service.card_url, binding=binding)
    first, elapsed, control = [], [], []
    before = len(service.calls)
    for i in range(12):
        start = perf_counter_ns()
        result = await outbound.send(card, service.token, stream=True, **dict(INPUT, message_id=f"op-{i}"))
        mid = perf_counter_ns()
        assert result.text == "甲8\n乙9" and result.state == "completed"
        call = service.calls[-1]
        start_control = perf_counter_ns()
        raw = await replay(network, service, call)
        end = perf_counter_ns()
        assert call == service.calls[-1] and call[3]
        lines = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith(b"data: ")]
        assert [frame.get("result", frame) for frame in lines] == expected
        if i:
            first.append(result.first_frame_ms)
            elapsed.append(round((mid - start) / 1e6, 3))
            control.append(round((end - start_control) / 1e6, 3))
    assert len(service.calls) - before == len(sent) == 24
    chunks = [expected[:4], expected]

    def interrupt(path, request):
        chunk = chunks.pop(0)
        if binding == "JSONRPC":
            return [{"jsonrpc": "2.0", "id": request["id"], "result": item} for item in chunk]
        return chunk

    service.respond = interrupt
    try:
        await outbound.send(card, service.token, stream=True, **dict(INPUT, message_id="recovery"))
        raise AssertionError("partial output delivered")
    except outbound.WireError as failure:
        assert failure.submitted and failure.result.task_id == TASK["task_id"] and not failure.result.text
    resumed = await outbound.subscribe(card, service.token, **TASK)
    assert resumed.state == "completed" and resumed.text == "甲8\n乙9"
    operations = [body.get("method", path) for _, path, body, _ in service.calls[before + len(sent):]]
    assert operations == (["SendStreamingMessage", "SubscribeToTask"] if binding == "JSONRPC" else
                          ["/agent/message:stream", "/agent/tasks/inventory-1:subscribe"])
    return dict(binding=binding, head=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                baseline_transport=BASE, environment="loopback, concurrency 1, alternating, new clients",
                warmup_pairs=1, measured_pairs=len(first), requests_including_warmup=len(sent),
                recovery=dict(operations=operations, frames=[4, len(expected)], duplicate_fragments=0,
                              state=resumed.state, task=resumed.task_id, context=resumed.context_id),
                frames_including_warmup=sum(sent), failures=0, wrong_outputs=0, client_ms=distribution(elapsed),
                client_first_frame_ms=distribution(first), baseline_raw_transport_ms=distribution(control))


if __name__ == "__main__":
    network = baseline()
    with peer() as service:
        os.environ["AET_MCP_ENDPOINTS"] = f"{service.card_url},{service.endpoint}"
        for binding in BINDINGS:
            print(json.dumps(asyncio.run(measure(network, service, binding))))
