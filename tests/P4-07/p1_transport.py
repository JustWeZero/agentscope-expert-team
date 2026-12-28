"""Measure only the P1-22 transport against the independent P4 warehouse."""

import asyncio
import json
import os
import platform
import subprocess
import sys
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from statistics import median
from time import perf_counter_ns
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/e2e/external")]

import warehouse

from app.gateway.mcp.transport import session, tools

DAY = "2026-12-01"
ARGS = {"date": DAY}


async def sample(peer):
    offset = len(peer.events())
    start = perf_counter_ns()
    async with session(peer.url, peer.token) as client:
        initialized = perf_counter_ns()
        index = await tools(client)
        assert list(index) == ["stock_agent"]
        tool = index["stock_agent"]
        assert tool.accepts(ARGS)
        listed = perf_counter_ns()
        result = await client.call_tool(tool.name, ARGS)
        assert not result.is_error
        assert result.structured_content == {
            "date": DAY, "quantity": 12, "ref": f"stock-B-{DAY}",
            "conditions": {"日期": DAY}, "数量": 12,
        }
        received = perf_counter_ns()
    end = perf_counter_ns()
    events = peer.events()[offset:]
    assert [e["method"] for e in events] == [
        "initialize", "notifications/initialized", "tools/list", "tools/call"
    ]
    assert all(e["subject"] == peer.subject and e["version"] == 1 for e in events)
    call = events[-1]
    assert call["tool"] == "stock_agent" and call["arguments"] == ARGS
    assert call["observation"] == "succeeded" and not call["posted"]
    return dict(
        total_ns=end - start, init_ns=initialized - start, list_ns=listed - initialized,
        call_ns=received - listed, close_ns=end - received, events=events,
    )


async def main():
    with warehouse.warehouse("query") as peer, patch.dict(os.environ, AET_MCP_ENDPOINTS=peer.url):
        cold = await sample(peer)
        warm = [await sample(peer) for _ in range(7)]
    times = [item["total_ns"] for item in warm]
    print(json.dumps(dict(
        path="P1-22 MCP transport", python=platform.python_version(), os=platform.platform(),
        mcp=version("mcp"), concurrency=1,
        head=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        warehouse_sha256=sha256(Path(warehouse.__file__).read_bytes()).hexdigest(),
        cold=cold, samples=warm, median_ns=median(times), min_ns=min(times), max_ns=max(times),
    )))


if __name__ == "__main__":
    asyncio.run(main())
