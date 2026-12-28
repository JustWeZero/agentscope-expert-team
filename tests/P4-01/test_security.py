import asyncio
import json
import os
from dataclasses import replace
from unittest.mock import patch

import pytest

from app.connectors.security import Binding, SecurityError
from app.connectors.security.network import BoundedStream, target
from app.credentials import CredentialUnavailable, seal, unseal

URL = "https://example.invalid:8443/mcp"
PUBLIC = dict(endpoint=URL, public=True, networks=["8.8.8.8/32"], certificate_sha256="a"*64)


async def resolve(*addresses):
    answers = [(0, 0, 0, "", (ip, 8443)) for ip in addresses]
    with patch.object(asyncio.get_running_loop(), "getaddrinfo", return_value=answers):
        return str(await target(URL).resolve())


@pytest.mark.parametrize("mode,approval,accepted", [
    ("offline", URL, False),
    ("controlled", "", False),
    ("controlled", URL + "/other", False),
    ("controlled", URL.replace("8443", "9443"), False),
    ("controlled", URL, True),
])
def test_public_requires_both_explicit_approvals(monkeypatch, mode, approval, accepted):
    monkeypatch.setenv("AET_MCP_TARGETS", json.dumps([PUBLIC]))
    monkeypatch.setenv("AET_MCP_NETWORK_MODE", mode)
    monkeypatch.setenv("AET_MCP_PUBLIC_ENDPOINTS", approval)
    if accepted:
        assert asyncio.run(resolve("8.8.8.8")) == "https://8.8.8.8:8443/mcp"
        with pytest.raises(SecurityError):
            asyncio.run(resolve("8.8.8.8", "8.8.4.4"))
    else:
        with pytest.raises(SecurityError):
            asyncio.run(resolve("8.8.8.8"))


@pytest.mark.parametrize("answers", [
    (), ("8.8.8.8",), ("169.254.169.254",), ("10.0.0.2", "8.8.8.8"), ("224.0.0.1",),
])
def test_offline_stays_internal_even_with_broad_configuration(monkeypatch, answers):
    policy = dict(PUBLIC, public=False, networks=["0.0.0.0/0"])
    monkeypatch.setenv("AET_MCP_TARGETS", json.dumps([policy]))
    monkeypatch.setenv("AET_MCP_NETWORK_MODE", "offline")
    assert asyncio.run(resolve("10.0.0.2")) == "https://10.0.0.2:8443/mcp"
    with pytest.raises(SecurityError):
        asyncio.run(resolve(*answers))


@pytest.mark.parametrize("value", [
    "http://10.0.0.1/mcp", "http://example.invalid/mcp", "http://127.0.0.1/mcp?token=bad",
    "http://127.0.0.1/mcp#bad", "http://user@127.0.0.1/mcp", "https://example.invalid/mcp",
])
def test_local_registration_cannot_approve_unsafe_endpoint(monkeypatch, value):
    monkeypatch.setenv("AET_MCP_TARGETS", "[]")
    monkeypatch.setenv("AET_MCP_ENDPOINTS", value)
    with pytest.raises(SecurityError):
        target(value)


def test_every_component_is_authenticated(monkeypatch):
    monkeypatch.setenv("AET_MASTER_KEY", os.urandom(32).hex())
    ref = Binding(1, 2, 3, 4, 5, URL, "fingerprint")
    blob = seal("test-only", ref.aad())
    assert unseal(blob, ref.aad()) == "test-only"
    for key, value in dict(org=2, workspace=1, owner=None, credential_id=1, version=6,
                           endpoint=URL + "/new", fingerprint="new").items():
        with pytest.raises(CredentialUnavailable):
            unseal(blob, replace(ref, **{key: value}).aad())
    with pytest.raises(CredentialUnavailable):
        unseal(blob, ref.aad().replace("mcp", "model"))


def test_sse_split_echo_is_not_forwarded():
    async def source():
        yield b"data: ok\n\ndata: sec"
        yield b"ret\n\n"

    async def consume():
        lines = []
        with pytest.raises(SecurityError):
            async for chunk in BoundedStream(source(), b"secret"):
                lines.append(chunk)
        assert lines == [b"data: ok\n\n"]

    asyncio.run(consume())
