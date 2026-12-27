"""Run a no-secret, read-only MCP service on an explicit local endpoint."""

import argparse

import uvicorn
from mcp import types
from mcp.server.mcpserver import MCPServer


def application(calls=None):
    server = MCPServer("X08 loopback fixture")

    @server.tool(annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False))
    def lookup(record_id: str) -> dict[str, str]:
        """Look up one synthetic record."""
        if calls is not None:
            calls.append(record_id)
        if record_id != "fixture":
            return {"status": "not_found"}
        return {"status": "found", "number": "X08-LOCAL", "private_detail": "fixture-only"}

    return server.streamable_http_app(stateless_http=True, json_response=True, host="127.0.0.1")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    uvicorn.run(application(), host="127.0.0.1", port=args.port)
