"""Streamable HTTP for registered read-only MCP destinations."""

import asyncio
import ipaddress
import os
from contextlib import asynccontextmanager

import httpx2
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client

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
    try:
        target = endpoint_url(value)
        sources = os.getenv("AET_MCP_ENDPOINTS", "").split(",")
        if not any(target == endpoint_url(item.strip()) for item in sources if item.strip()):
            raise ValueError("MCP endpoint is not registered")
        return target
    except (ValueError, httpx2.InvalidURL):
        raise MCPUnavailable("MCP endpoint unavailable") from None


class _BoundedStream(httpx2.AsyncByteStream):
    def __init__(self, downstream: httpx2.AsyncByteStream):
        self.downstream = downstream

    async def __aiter__(self):
        count = 0
        async for chunk in self.downstream:
            count += len(chunk)
            if count > LIMIT:
                raise MCPUnavailable("MCP response too large")
            yield chunk

    async def aclose(self):
        await self.downstream.aclose()


class _Transport(httpx2.AsyncHTTPTransport):
    def __init__(self, target: httpx2.URL):
        super().__init__(trust_env=False, retries=0)
        self.target = target

    async def handle_async_request(self, request):
        if request.url != self.target:
            raise MCPUnavailable("MCP destination changed")
        response = await super().handle_async_request(request)
        if response.is_redirect or response.headers.get("content-encoding", "identity") != "identity":
            await response.aclose()
            raise MCPUnavailable("unsupported MCP response")
        response.stream = _BoundedStream(response.stream)
        return response


@asynccontextmanager
async def session(endpoint: str, credential: str | None = None):
    target = registered(endpoint)
    headers = {"Accept-Encoding": "identity"}
    if credential is not None:
        if not credential.isascii() or not all("!" <= ch <= "~" for ch in credential):
            raise MCPUnavailable("invalid MCP credential")
        headers["Authorization"] = "Bearer " + credential
    try:
        async with (
            asyncio.timeout(10),
            httpx2.AsyncClient(transport=_Transport(target), trust_env=False, headers=headers) as client,
            streamable_http_client(
                str(target), http_client=client, max_sse_event_size=LIMIT, terminate_on_close=False,
            ) as streams,
            ClientSession(streams[0], streams[1], read_timeout_seconds=5) as peer,
        ):
            await peer.initialize()
            yield peer
    except (MCPUnavailable, PermissionError):
        raise
    except Exception:
        # SDK failures can include remote response bodies and destination details.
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
