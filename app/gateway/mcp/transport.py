"""Streamable HTTP for registered read-only MCP destinations."""

import ipaddress
from contextlib import asynccontextmanager

import httpx2
from mcp import ClientSession, types

from contracts.tools.mcp import ToolSpec

LIMIT = 128 * 1024


class MCPUnavailable(Exception):
    pass


def endpoint_url(value: str) -> httpx2.URL:
    target = httpx2.URL(value)
    if (
        not target.host or target.userinfo or target.query or target.fragment
        or target.scheme not in ("http", "https") or target.path == "/"
    ):
        raise ValueError("expected a registered MCP endpoint")
    if target.scheme == "http":
        try:
            loopback = ipaddress.ip_address(target.host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ValueError("plaintext MCP is restricted to loopback")
    return target


def registered(value: str) -> httpx2.URL:
    from app.connectors.security.network import SecurityError, target

    try:
        return target(value).url
    except SecurityError:
        raise MCPUnavailable("MCP endpoint unavailable") from None


@asynccontextmanager
async def session(endpoint: str, credential: str | None = None):
    from app.connectors.security.network import connect, target

    try:
        async with connect(target(endpoint), credential, timeout=10) as peer:
            yield peer.client
    except (MCPUnavailable, PermissionError):
        raise
    except Exception:
        raise MCPUnavailable("MCP request unavailable") from None


async def tools(peer: ClientSession) -> dict[str, ToolSpec]:
    index = {}
    cursor = None
    for _ in range(4):
        params = types.PaginatedRequestParams(cursor=cursor) if cursor else None
        page = await peer.list_tools(params=params)
        for info in page.tools:
            if not info.annotations or info.annotations.read_only_hint is not True or info.annotations.destructive_hint is True:
                continue
            if info.name in index or len(index) >= 64:
                raise MCPUnavailable("MCP tool list unavailable")
            index[info.name] = ToolSpec.model_validate({
                "name": info.name, "description": info.description or "", "parameters": info.input_schema,
            })
        cursor = page.next_cursor
        if not cursor:
            return index
    raise MCPUnavailable("MCP tool list unavailable")
