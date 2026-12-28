"""Credential-layer fixtures. Publication and expert binding use the G09 integration suite."""

import asyncio
import os
import secrets
import sys
from unittest.mock import patch

import pytest

from run import ROOT, admin, emit, installation, member, other
from app.connectors import security
from app.storage import Scope, scoped

sys.path.insert(0, str(ROOT / "tests/e2e/external"))
from warehouse import warehouse


async def check_isolation(db, gateway, service):
    db.execute("INSERT INTO principal(org_id) VALUES (1)")
    second = Scope(*db.execute(
        """INSERT INTO membership(org_id,workspace_id,principal_id) VALUES (1,1,3)
           RETURNING scope_id,org_id,workspace_id,principal_id"""
    ).fetchone())
    with scoped(gateway, admin):
        shared = security.store(gateway, admin, service.url, service.token, shared=True)
    with scoped(gateway, member):
        private = security.store(gateway, member, service.url, secrets.token_hex(24))
        with pytest.raises(security.SecurityError):
            security.store(gateway, member, service.url, service.token, shared=True)

    denied = []
    for scope, credential, version, shared_mode in (
        (member, shared, 1, False),
        (member, private, 1, True),
        (admin, private, 1, False),
        (second, private, 1, False),
        (other, shared, 1, True),
        (second, shared, 2, True),
    ):
        with pytest.raises(security.SecurityError):
            async with security.session(gateway, scope, service.url, credential, version, shared=shared_mode):
                raise AssertionError("incorrect credential binding")
        denied.append(dict(scope=scope.scope_id, source="shared" if credential == shared else "personal",
                           version=version, as_shared=shared_mode))
    assert service.events() == []
    emit("X34-shared-binding", denied=denied, unauthorized_requests=0, unauthorized_business=0)

    for scope, date, expected in ((member, "2026-12-01", 12), (second, "2026-12-02", 10)):
        offset = len(service.events())
        approvals = []
        async with security.session(gateway, scope, service.url, shared, 1, shared=True) as peer:
            assert peer.subject == service.subject
            assert [tool.name for tool in await peer.list_tools()] == ["stock_agent"]
            result = await peer.call_tool(
                "stock_agent", {"date": date}, authorize=lambda: approvals.append(scope.scope_id),
            )
            assert result.structured_content["quantity"] == expected
            db.execute("UPDATE membership SET enabled=false WHERE scope_id=%s", (scope.scope_id,))
            with pytest.raises(PermissionError):
                await peer.call_tool(
                    "stock_agent", {"date": date}, authorize=lambda: approvals.append(scope.scope_id),
                )
        with pytest.raises(PermissionError):
            async with security.session(gateway, scope, service.url, shared, 1, shared=True):
                raise AssertionError("disabled membership")
        assert approvals == [scope.scope_id]
        events = service.events()[offset:]
        methods = [event["method"] for event in events]
        assert methods == ["initialize", "notifications/initialized", "tools/list", "tools/call"]
        assert all(event["subject"] == service.subject and event["version"] == 1 for event in events)
        assert events[-1]["arguments"] == {"date": date} and events[-1]["tool"] == "stock_agent"
        assert events[-1]["ref"] == "stock-B-" + date
        emit("X34-shared-session", scope=scope.scope_id, principal=scope.principal_id, ledger=events, date=date,
             quantity=expected, subject=peer.subject, credential_version=1, after_revocation=0)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions must be enabled")
    with installation() as (db, gateway, _), warehouse("query") as service, patch.dict(
        os.environ, AET_MASTER_KEY=secrets.token_hex(32), AET_MCP_ENDPOINTS=service.url,
    ):
        asyncio.run(check_isolation(db, gateway, service))
