"""Exercise the independent warehouse through the project's Streamable HTTP client."""

import asyncio
import json

import pytest

from app.gateway.mcp.transport import MCPUnavailable, session, tools
from warehouse import VERSION, warehouse


def calls(peer):
    return [event for event in peer.events() if event["method"] == "tools/call"]


def test_stock_and_contract_drift(monkeypatch):
    async def run(peer):
        async with session(peer.url, peer.token) as client:
            assert client.protocol_version == VERSION
            stock = await tools(client)
            assert list(stock) == ["stock_agent"] and not calls(peer)
            for day, quantity in (("2026-12-01", 12), ("2026-12-02", 10)):
                result = await client.call_tool("stock_agent", {"date": day})
                assert result.structured_content == dict(
                    date=day, quantity=quantity, ref="stock-B-" + day, conditions={"日期": day}, 数量=quantity
                )
            peer.drift()
            assert (await tools(client))["stock_agent"].fingerprint() != stock["stock_agent"].fingerprint()
            peer.drift("tools")
            assert {tool.name for tool in (await client.list_tools()).tools} == {"stock_agent", "transfer"}
            assert len(calls(peer)) == 2 and not any(event["posted"] for event in peer.events())

    with warehouse() as peer:
        monkeypatch.setenv("AET_MCP_ENDPOINTS", peer.url)
        asyncio.run(run(peer))


def test_lost_receipt_and_rotated_subject(monkeypatch):
    async def run(peer):
        op = {"operation_id": "81"}
        old = peer.token
        peer.fault("drop")
        with pytest.raises(MCPUnavailable):
            async with session(peer.url, old) as client:
                await client.call_tool("transfer", op | {"quantity": 8})
        posted, = calls(peer)
        assert posted["posted"] and posted["reply"] == "dropped"
        peer.fault("ok")
        peer.rotate()
        with pytest.raises(MCPUnavailable):
            async with session(peer.url, old):
                pytest.fail("old credential accepted")
        async with session(peer.url, peer.token) as client:
            status = (await client.call_tool("status", op)).structured_content
            assert status == op | {"state": "accepted", "id": posted["ref"]}
            assert (await client.call_tool("stop", op)).structured_content["state"] == "stop_requested"
            assert (await client.call_tool("status", op)).structured_content == status
            peer.complete("81")
            result = (await client.call_tool("read", op)).structured_content
            assert result == status | {"state": "succeeded", "quantity": 8, "ref": "transfer-" + posted["ref"]}
        peer.rotate("warehouse-another")
        async with session(peer.url, peer.token) as client:
            assert (await client.call_tool("read", op)).is_error
        assert sum(event["posted"] for event in calls(peer)) == 1
        assert old not in json.dumps(peer.events()) and peer.token not in json.dumps(peer.events())

    with warehouse("jobs") as peer:
        monkeypatch.setenv("AET_MCP_ENDPOINTS", peer.url)
        asyncio.run(run(peer))


def test_submit_counts_even_duplicate_writes(monkeypatch):
    async def run(peer):
        async with session(peer.url, peer.token) as client:
            assert [tool.name for tool in (await client.list_tools()).tools] == ["transfer"]
            for _ in range(2):
                await client.call_tool("transfer", {"operation_id": "repeat", "quantity": 3})
            assert (await client.call_tool("status", {"operation_id": "repeat"})).is_error
        assert len({event["ref"] for event in calls(peer) if event["posted"]}) == 2

    with warehouse("submit") as peer:
        monkeypatch.setenv("AET_MCP_ENDPOINTS", peer.url)
        asyncio.run(run(peer))
