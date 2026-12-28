"""Probe the limits of a P1-22 ToolSpec fingerprint without a business call."""

import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/e2e/external")]

from warehouse import warehouse

from app.gateway.mcp.transport import session, tools


async def probe():
    with warehouse("query") as peer, patch.dict(os.environ, AET_MCP_ENDPOINTS=peer.url):
        for change in ("none", "description", "schema", "output", "tools"):
            peer.drift(change)
            offset = len(peer.events())
            async with session(peer.url, peer.token) as client:
                index = await tools(client)
                live = (await client.list_tools()).tools
            events = peer.events()[offset:]
            assert [e["method"] for e in events] == [
                "initialize", "notifications/initialized", "tools/list", "tools/list"
            ]
            entry = next(tool for tool in live if tool.name == "stock_agent")
            print(json.dumps(dict(
                change=change,
                name=entry.name,
                description=entry.description,
                inputs=entry.input_schema["required"],
                outputs=entry.output_schema["required"],
                advertised=[tool.name for tool in live],
                read_only=list(index),
                p1_fingerprint=index[entry.name].fingerprint(),
                business_calls=sum(e["method"] == "tools/call" for e in events),
            )))


if __name__ == "__main__":
    asyncio.run(probe())
