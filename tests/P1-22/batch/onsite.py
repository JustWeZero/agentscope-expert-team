"""Authenticated HTTP task, MCP streamable HTTP and gateway on three loopback ports."""

import asyncio
import json
import os
import sys
from pathlib import Path
from statistics import median
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from mcp import types
from mcp.server.mcpserver import MCPServer

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-23/server"), str(ROOT / "tests/P1-22")]
import dual
import protocol

from app.gateway.mcp import transport
from app.skills.packages import Manifest, Tool
from app.storage import scoped
from app.tools import capabilities
from contracts.tools.mcp import ToolRef

PRIVATE = "DO-NOT-EXPOSE-74192"
TAIL = "末尾版本-7549"


def application(log):
    server = MCPServer("batch")

    @server.tool(
        annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False)
    )
    async def lookup(record_id: str) -> dict[str, str | bool]:
        """Read one test ID."""
        log.entered.append(record_id)
        log.active += 1
        log.peak = max(log.active, log.peak)
        try:
            if log.parallel:
                for _ in range(120):
                    if len(log.entered) == 2:
                        break
                    await asyncio.sleep(0.02)
            if log.parallel and record_id == "A":
                for _ in range(120):
                    if "B" in log.done:
                        break
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.05)
            if log.cancel and record_id == "A":
                assert log.cancel()["command"] == "cancel"
            if record_id == "E":
                raise ValueError("synthetic tool error")
            value = "记录-" + record_id
            if record_id == "L":
                value = "第 42 项记录\n" * 2400 + "\npassword=" + PRIVATE + "\n" + TAIL
            return {
                "status": "ok",
                "value": value,
                "private_detail": PRIVATE,
                "end": record_id == "A",
            }
        finally:
            log.done.append(record_id)
            log.active -= 1

    return server.streamable_http_app(
        stateless_http=True, json_response=True, host="127.0.0.1"
    )


async def advertised(address):
    async with transport.session(address) as peer:
        return (await transport.tools(peer))["lookup"]


def configure(admin, expert, address, lazy):
    tool = Tool(
        spec=asyncio.run(advertised(address)),
        load="lazy" if lazy else "preload",
        fields=("status", "value", "end"),
    )
    manifest = Manifest(name="read-only", endpoint=address, tools=(tool,))
    with scoped(admin, dual.SCOPE):
        package = capabilities.install(admin, dual.SCOPE, manifest)
        pid = int(package["package_id"])
        capabilities.publish(admin, dual.SCOPE, pid, 1)
        ref = ToolRef(
            package_id=str(pid),
            version=1,
            name="lookup",
            fingerprint=tool.spec.fingerprint(),
        )
        capabilities.bind_expert(
            admin, dual.SCOPE, expert.resource_id, expert.version, (ref,)
        )
    return pid


def reply(self):
    assert self.authorized()
    model = self.server
    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
    name = "discover_capability" if model.lazy else "lookup"
    declared = [t["function"]["name"] for t in body["tools"]]
    assert name in declared and ("lookup" in declared) != model.lazy
    assert PRIVATE not in str(body)
    model.book.append(body)
    self.send_response(200)
    self.send_header("Content-Type", "text/event-stream")
    self.end_headers()
    generation = "gen_" + uuid4().hex
    actions = {
        1: {"action": "list"},
        2: {"action": "inspect", "kind": "tool", "name": "lookup"},
    }
    gate = actions.get(len(model.book)) if model.lazy else None

    def arguments(item):
        if gate:
            return gate
        params = {"record_id": item}
        if model.lazy:
            return {
                "action": "call",
                "kind": "tool",
                "name": "lookup",
                "arguments": params,
            }
        return params

    calls = [
        {
            "index": i,
            "id": "call_" + item,
            "type": "function",
            "function": {
                "name": name,
                "arguments": json.dumps(arguments(item)),
            },
        }
        for i, item in enumerate([gate["action"]] if gate else model.batch)
    ]
    final = len(model.book) == (4 if model.lazy else 2)

    def frame(delta, reason):
        self.send(
            {
                "id": generation,
                "model": model.model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
            }
        )

    frame(
        {"role": "assistant", "content": "已核对"}
        if final
        else {"role": "assistant", "content": "分别查询", "tool_calls": calls},
        None,
    )
    frame({}, "stop" if final else "tool_calls")
    self.wfile.write(b"data: [DONE]\n\n")


def exercise(user, db, model, run, log, letters, parallel=False, cancel=False):
    log.entered, log.done, log.active, log.peak, log.parallel, log.cancel = (
        [],
        [],
        0,
        0,
        parallel,
        None,
    )
    model.batch = letters
    model.book.clear()
    response = user.post(
        "tasks",
        headers={"Idempotency-Key": uuid4().hex},
        json={
            "command": "submit",
            "message": "核对指定记录",
            "resource_id": str(model.expert.resource_id),
            "version": model.expert.version,
        },
    )
    assert response.status_code == 200, response.text
    root = response.json()["root_id"]
    path = f"tasks/{root}"
    if cancel:

        def cancel_now():
            stop = user.get(path).json()["allowed_actions"][0]
            return user.post(
                path + "/cancel", headers={"Idempotency-Key": uuid4().hex}, json=stop
            ).json()

        log.cancel = cancel_now
    args = {"expected_reads": 0}
    if parallel:
        args["read_concurrency"] = 2
    if cancel:
        args["expected_state"] = "sandbox_unavailable"
    run(**args)
    snapshot = user.get(path).json()
    if cancel:
        assert log.entered == ["A"] and snapshot["state"] == "cancelled"
        assert len(model.book) == 1
        dual.emit("cancelled", started=log.entered, model_posts=1)
        return
    assert (
        len(model.book) == (4 if model.lazy else 2) and snapshot["state"] == "done"
    ), snapshot["state"]
    results = [m for m in model.book[-1]["messages"] if m["role"] == "tool"]
    if model.lazy:
        assert [json.loads(m["content"])["operation"] for m in results[:2]] == [
            "list",
            "inspect",
        ]
        results = results[2:]
    ids = [m["tool_call_id"] for m in results]
    assert ids == ["call_" + letter for letter in letters]
    assert log.peak == (2 if parallel else 1), (log.entered, log.done, log.peak)
    assert log.done == (list("BA") if parallel else list(letters))
    receipts = db.execute(
        """SELECT ordinal,call_id,consumed_by IS NOT NULL FROM tool_call JOIN task USING(scope_id,task_id)
           WHERE root_id=%s AND call_id NOT IN ('call_list','call_inspect') ORDER BY ordinal""",
        (root,),
    ).fetchall()
    assert receipts == [(i, item, True) for i, item in enumerate(ids)]
    assert (
        PRIVATE not in str(snapshot) and PRIVATE not in user.get(path + "/events").text
    )
    items = [a["tool"] for a in snapshot["activity"] if a["kind"] == "tool.finished"]
    if model.lazy:
        assert all(not (item or {}).get("detail") for item in items[:2])
        items = items[2:]
    if "E" in letters:
        assert (
            "error" in json.loads(results[0]["content"])
            and items[0]["status"] == "error"
        )
        assert json.loads(results[1]["content"])["truncated"]
        assert items[1]["status"] == "ok" and items[1]["result_ref"]
    else:
        assert json.loads(results[0]["content"])["value"]["end"] is True
        assert [json.loads(m["content"])["value"]["value"] for m in results] == [
            "记录-A",
            "记录-B",
        ]
    dual.emit(
        "batch",
        started=log.entered,
        completed=log.done,
        peak=log.peak,
        feedback=ids,
        statuses=[item["status"] for item in items],
        model_posts=len(model.book),
        consumed=receipts,
    )
    return items[-1]["result_ref"]


def timing(user, target, ref):
    for offset in (0, -4096):
        samples = []
        for _ in range(5):
            start = perf_counter()
            segment = user.get(target, params=ref | {"offset": offset, "limit": 4096})
            samples.append(round(1000 * (perf_counter() - start), 2))
            assert segment.status_code == 200 and len(segment.json()["text"]) == 4096
            assert (TAIL in segment.text) == (
                offset < 0
            ) and PRIVATE not in segment.text
        dual.emit(
            "timing", offset=offset, samples_ms=samples, median_ms=median(samples)
        )


def check(lazy=False):
    log = SimpleNamespace()
    with (
        patch.object(protocol, "application", application),
        protocol.endpoint(log) as address,
        patch.dict(os.environ, AET_MCP_ENDPOINTS=address),
        dual.session() as (_, _, user, admin, _, _, model, run),
        patch.object(dual.Handler, "reply", reply),
    ):
        model.lazy = lazy
        pid = configure(admin, model.expert, address, lazy)
        if not lazy:
            exercise(user, admin, model, run, log, "AB")
            exercise(user, admin, model, run, log, "AB", parallel=True)
        ref = exercise(user, admin, model, run, log, "EL")
        root = ref.pop("root_id")
        target = f"tasks/{root}/results/{ref.pop('ref')}"
        result = user.get(target, params=ref | {"offset": -100, "limit": 100})
        assert (
            result.status_code == 200
            and TAIL in result.text
            and PRIVATE not in result.text
        )
        timing(user, target, ref)
        if not lazy:
            exercise(user, admin, model, run, log, "AB", cancel=True)
        with scoped(admin, dual.SCOPE):
            capabilities.enable(admin, dual.SCOPE, pid, 2, False)
        assert user.get(target, params=ref).status_code == 404
        dual.emit(
            "PASS",
            lazy=lazy,
            tail=TAIL,
            after_revoke=404,
            total=result.json()["total"],
            callers=admin.execute(
                "SELECT count(*) FROM capability_dispatch"
            ).fetchone()[0],
        )


if __name__ == "__main__":
    check("--lazy" in sys.argv)
