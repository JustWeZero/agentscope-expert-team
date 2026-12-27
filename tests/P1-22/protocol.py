"""Check actual loopback MCP negotiation and calls with the project's SDK."""

import asyncio
import os
import socket
import sys
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from unittest.mock import patch

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.gateway.mcp.transport import MCPUnavailable, session, tools
from mcp_example import application


@contextmanager
def endpoint(calls, wrap=None):
    with socket.socket() as socket_:
        socket_.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{socket_.getsockname()[1]}/mcp"
        app = application(calls)
        server = uvicorn.Server(uvicorn.Config(
            wrap(app) if wrap else app, access_log=False, log_level="warning"
        ))
        thread = Thread(target=server.run, kwargs={"sockets": [socket_]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while not server.started:
                assert thread.is_alive() and monotonic() < deadline
                sleep(0.02)
            yield address
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()


async def probe(address, calls):
    try:
        async with session(address):
            raise AssertionError("unregistered destination contacted")
    except MCPUnavailable:
        assert not calls
    with patch.dict(os.environ, AET_MCP_ENDPOINTS=address):
        async with session(address) as client:
            definitions = await tools(client)
            lookup = definitions["lookup"]
            assert lookup.accepts({"record_id": "fixture"})
            assert not lookup.accepts({"record_id": "fixture", "unexpected": "field"})
            result = await client.call_tool("lookup", {"record_id": "fixture"})
            assert result.structured_content["number"] == "X08-LOCAL"
    assert calls == ["fixture"]
    print("PASS loopback MCP initialize, list_tools and call_tool")


if __name__ == "__main__":
    calls = []
    with endpoint(calls) as address:
        asyncio.run(probe(address, calls))
