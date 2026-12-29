"""MCP transport for deployment-approved targets. Only the gateway holds the bearer."""

import asyncio
import json
import os
import re
import socket
import ssl
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from ipaddress import ip_address, ip_network
from pathlib import Path

import httpx2
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client

from app.gateway.mcp.transport import LIMIT, endpoint_url
from app.identity import Rejected

INTERNAL = tuple(map(ip_network, (
    "127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
)))


class SecurityError(Rejected):
    pass


class RateLimited(SecurityError):
    def __init__(self, retry_after: str | None):
        super().__init__(429, "mcp_rate_limited", "MCP 服务暂时限制请求频率。")
        self.retry_after = retry_after


def denied():
    return SecurityError(403, "mcp_destination", "请检查 MCP 端点、证书和部署方网络策略。")


def unavailable():
    return SecurityError(502, "mcp_unavailable", "MCP 连接失败，请检查服务与凭据后重新检测。")


@dataclass(frozen=True)
class Target:
    url: httpx2.URL
    networks: tuple
    public: bool = False
    certificate: str = ""
    ca: str | None = None

    @property
    def fingerprint(self) -> str:
        return sha256(json.dumps([str(self.url), self.certificate, self.ca]).encode()).hexdigest()

    async def resolve(self):
        if self.url.scheme == "http":
            return self.url
        rows = await asyncio.get_running_loop().getaddrinfo(
            self.url.host, self.url.port or 443, type=socket.SOCK_STREAM
        )
        addresses = [ip_address(row[4][0]) for row in rows]
        if not addresses:
            raise denied()
        for ip in addresses:
            internal = any(ip in net for net in INTERNAL)
            if not any(ip in net for net in self.networks) or (
                not (ip.is_global and not ip.is_multicast and not ip.is_reserved)
                if self.public else not internal
            ):
                raise denied()
        return self.url.copy_with(host=str(addresses[0]))


def target(endpoint: str) -> Target:
    try:
        url = endpoint_url(endpoint)
        if str(url) != endpoint or "%" in url.host:
            raise denied()
        if url.scheme == "http":
            if endpoint in (item.strip() for item in os.getenv("AET_MCP_ENDPOINTS", "").split(",")):
                return Target(url, ())
            raise denied()
        rows = json.loads(os.getenv("AET_MCP_TARGETS", "[]"))
        config, = [row for row in rows if row["endpoint"] == endpoint]
        networks = tuple(map(ip_network, config["networks"]))
        certificate = config["certificate_sha256"]
        if not networks or not re.fullmatch(r"[0-9a-f]{64}", certificate):
            raise denied()
        public = config.get("public") is True
        if public and (
            os.getenv("AET_MCP_NETWORK_MODE", "offline") != "controlled"
            or endpoint not in os.getenv("AET_MCP_PUBLIC_ENDPOINTS", "").split(",")
        ):
            raise denied()
        ca = Path(config["ca_file"]).read_text("ascii") if config.get("ca_file") else None
        return Target(url, networks, public, certificate, ca)
    except (OSError, ValueError, TypeError, KeyError, httpx2.InvalidURL):
        raise denied() from None


class BoundedStream(httpx2.AsyncByteStream):
    def __init__(self, stream, secret, *, limit=LIMIT):
        self.limit = limit
        self.stream = stream
        self.secret = secret

    async def __aiter__(self):
        total = 0
        pending = bytearray()
        async for chunk in self.stream:
            total += len(chunk)
            if total > self.limit:
                raise unavailable()
            pending.extend(chunk)
            if self.secret and self.secret in pending:
                raise unavailable()
            end = pending.rfind(b"\n") + 1
            if end:
                yield bytes(pending[:end])
                del pending[:end]
        if pending:
            yield bytes(pending)

    async def aclose(self):
        await self.stream.aclose()


class Transport(httpx2.AsyncHTTPTransport):
    def __init__(self, site, destination, token, *, limit=LIMIT):
        self.limit = limit
        context = ssl.create_default_context(cadata=site.ca) if site.certificate else False
        super().__init__(verify=context, trust_env=False, retries=0)
        self.site = site
        self.destination = destination
        self.subject = None
        self.initialized = False
        self.secret = token.encode("ascii") if token else None
        self.failure = None

    async def _verify(self, event, info):
        if event == "connection.start_tls.complete":
            stream = info["return_value"]
            der = stream.get_extra_info("ssl_object").getpeercert(binary_form=True)
            if sha256(der).hexdigest() != self.site.certificate:
                await stream.aclose()
                raise denied()

    async def handle_async_request(self, request):
        try:
            if request.url != self.site.url or request.method not in ("POST", "GET") or self.failure:
                raise denied()
            request.url = self.destination
            request.extensions.update(sni_hostname=self.site.url.host, trace=self._verify)
            response = await super().handle_async_request(request)
            try:
                if response.is_redirect:
                    raise denied()
                if request.method == "GET" and response.status_code == 405:
                    await response.aclose()
                    return httpx2.Response(405)
                if response.status_code == 429:
                    raise RateLimited(response.headers.get("Retry-After"))
                if not response.is_success or response.headers.get("content-encoding", "identity") != "identity":
                    raise unavailable()
                subject = response.headers.get("MCP-Subject")
                if subject is not None and (
                    not re.fullmatch(r"[!-~]{1,256}", subject) or "," in subject
                ):
                    raise unavailable()
                if self.initialized and self.subject != subject:
                    raise unavailable()
                self.subject = subject
                self.initialized = True
                if self.secret and any(self.secret in value for _, value in response.headers.raw):
                    raise unavailable()
                response.stream = BoundedStream(response.stream, self.secret, limit=self.limit)
                return response
            except Exception:
                await response.aclose()
                raise
        except SecurityError as exc:
            self.failure = exc
            raise
        except Exception:
            self.failure = unavailable()
            raise self.failure from None


class Peer:
    def __init__(self, client, transport, protocol):
        self.client = client
        self._transport = transport
        self.protocol_version = protocol
        self.subject = transport.subject
        self.endpoint_fingerprint = transport.site.fingerprint

    def _validate(self, result):
        if self._transport.secret and self._transport.secret in result.model_dump_json().encode():
            raise unavailable()

    async def invoke(self, name, args):
        try:
            result = await self.client.call_tool(name, args)
        except Exception:
            raise self._transport.failure or unavailable() from None
        self._validate(result)
        return result

    async def list_tools(self) -> list[types.Tool]:
        cursor = None
        tools = []
        for _ in range(4):
            params = types.PaginatedRequestParams(cursor=cursor) if cursor else None
            try:
                page = await self.client.list_tools(params=params)
            except Exception:
                raise self._transport.failure or unavailable() from None
            self._validate(page)
            tools.extend(page.tools)
            if len(tools) > 64 or len({t.name for t in tools}) != len(tools):
                raise unavailable()
            cursor = page.next_cursor
            if not cursor:
                return tools
        raise unavailable()


@asynccontextmanager
async def connect(site: Target, token: str | None = None, *, timeout: int = 10):
    transport = None
    failure = None
    try:
        async with asyncio.timeout(timeout):
            transport = Transport(site, await site.resolve(), token)
            headers = {"Accept-Encoding": "identity"}
            if token is not None:
                if not re.fullmatch(r"[!-~]{1,4096}", token):
                    raise unavailable()
                headers["Authorization"] = "Bearer " + token
            async with (
                httpx2.AsyncClient(
                    transport=transport, trust_env=False, follow_redirects=False,
                    timeout=timeout, headers=headers,
                ) as client,
                streamable_http_client(
                    str(site.url), http_client=client, max_sse_event_size=LIMIT, terminate_on_close=False,
                ) as streams,
                ClientSession(streams[0], streams[1], read_timeout_seconds=timeout) as peer,
            ):
                hello = await peer.initialize()
                try:
                    yield Peer(peer, transport, hello.protocol_version)
                except Exception as exc:
                    failure = exc
    except SecurityError:
        raise
    except Exception:
        raise failure or (transport and transport.failure) or unavailable() from None
    if failure:
        raise failure
