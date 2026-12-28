"""Exercise the published capability via a scoped role and an independent MCP ledger."""

import asyncio
import os
import secrets
import sys
from pathlib import Path
from unittest.mock import patch

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), *(str(ROOT / "tests" / p) for p in ("P4-02", "P1-18", "e2e/external"))]
from connections import publish, targets, write
from cross_revocation import check, credentials, environment, lab, record
from warehouse import warehouse

from app.connectors.capabilities import CapabilityDenied, MissingFields, ResultUnknown, ToolFailed, invoke, resolve
from app.storage import Scope, scoped
from contracts.agents import ConnectionRef

ARGS = {"date": "2026-12-01"}


def calls(service):
    return [e for e in service.events() if e["method"] == "tools/call"]


def member_scope(db, account):
    return Scope(*db.execute(
        """SELECT scope_id,org_id,workspace_id,principal_id FROM membership
           WHERE (workspace_id,principal_id)=(%s,%s)""",
        (int(account["workspace_id"]), int(account["principal_id"])),
    ).fetchone())


async def verify(db, scope, other, member, peer, jobs):
    peer.drift("description")
    ref = ConnectionRef.model_validate(publish(member, peer))
    write_ref = ConnectionRef.model_validate(publish(member, jobs, "调拨", "jobs"))
    assert not calls(peer) and not calls(jobs)
    with scoped(db, scope):
        cap = resolve(db, scope, ref, read_only=True)
        preview = cap.preview()
        assert preview["actions"] == ["submit"] and preview["fields"] == ["date"]
        assert preview["subject"] == peer.subject and preview["endpoint"] == peer.url
        assert preview["read_only"] and "untrusted" not in str(preview)
        assert peer.token not in str(preview) and "credential" not in str(preview)
        job = resolve(db, scope, write_ref)
        assert job.actions == ("submit", "query", "read", "stop")
        with pytest.raises(CapabilityDenied):
            resolve(db, scope, write_ref, read_only=True)
    record("G05-01", role="member", tool=ref.tool, version=ref.version,
           actions=cap.actions, fields=cap.fields, subject=cap.subject,
           peer_protocol=cap.protocol_version, job_declared=job.actions, business=0)

    admitted = []

    async def call(args=ARGS, *, user=scope, target=ref, action="submit", **kwargs):
        return await invoke(db, user, target, args, action=action,
                            authorize=kwargs.pop("authorize", lambda: admitted.append(action)), **kwargs)

    for action in ("stop", "follow_up", "query", "read", "cancel"):
        with pytest.raises(CapabilityDenied):
            await call(action=action)
    for extra in ("conversation", "token", "endpoint", "operation_id", "files"):
        with pytest.raises(CapabilityDenied):
            await call(ARGS | {extra: "unselected"})
    with pytest.raises(MissingFields) as error:
        await call({})
    assert error.value.fields == ("date",)
    with pytest.raises(CapabilityDenied):
        await call(user=other)
    for change in ({"version": 2}, {"fingerprint": "0" * 64}, {"tool": "transfer"}):
        with pytest.raises(CapabilityDenied):
            await call(target=ref.model_copy(update=change))
    with pytest.raises(CapabilityDenied):
        await call({"quantity": 1}, target=write_ref)
    assert not admitted and not calls(peer) and not calls(jobs)
    record("G05-02", denied_actions=["stop", "follow_up", "query", "read", "cancel"],
           extra_fields=5, missing=["date"], cross_user="denied", incorrect_binding=3, business=0)

    def revoked():
        raise CapabilityDenied("目标授权已撤销")

    with pytest.raises(CapabilityDenied):
        await call(authorize=revoked)
    for change in ("none", "schema", "output", "tools"):
        peer.drift(change)
        with pytest.raises(CapabilityDenied):
            await call()
    assert not admitted and not calls(peer)
    record("G05-03", denied_drift=["description", "schema", "output", "tools"],
           final_authorization="denied", business=0)

    peer.drift("description")
    result = await call()
    assert result["quantity"] == 12 and result["ref"] == "stock-B-2026-12-01"
    assert admitted == ["submit"] and len(calls(peer)) == 1
    assert calls(peer)[0]["arguments"] == ARGS
    assert calls(peer)[0]["subject"] == cap.subject and calls(peer)[0]["tool"] == cap.tool
    record("G05-04", receipt=result, outbound=calls(peer), extra_actions=0)
    for fault, expected in (("reject", ToolFailed), ("drop", ResultUnknown)):
        peer.fault(fault)
        before = len(calls(peer))
        with pytest.raises(expected):
            await call()
        assert len(calls(peer)) == before + 1
        record("G05-05", fault=fault, result=expected.__name__, requests=1, retries=0)

    path = f"agent-connections/{ref.id}"
    draft = check(member.get(path + "/draft"), 200).json()
    write(member, path + "/versions/1/disable", draft=draft)
    with pytest.raises(CapabilityDenied):
        await call()
    assert admitted == ["submit"] * 3 and len(calls(peer)) == 3 and not calls(jobs)
    record("G05-06", disabled="denied", new_requests=0, job_requests=0)
    await verify_jobs(job, jobs, call)


async def verify_jobs(job, service, call):
    operation = "local-job-1"
    args = {"quantity": 2}
    before = len(service.events())
    assert job.prepare(args, operation_id=operation) == (
        "transfer", {"quantity": 2, "operation_id": operation}
    )
    with pytest.raises(MissingFields) as missing:
        job.prepare({}, operation_id=operation)
    assert missing.value.fields == ("quantity",)
    with pytest.raises(CapabilityDenied):
        job.prepare({"quantity": 0}, operation_id=operation)
    assert len(service.events()) == before
    record("X40-prepare", simulated="local", missing=["quantity"], network_requests=0)

    async def execute(payload, action, op=operation):
        return await call(payload, action=action, target=job.ref, operation_id=op)

    for action in ("submit", "query"):
        for op in (None, "", " ", 1):
            with pytest.raises(CapabilityDenied):
                await execute(args if action == "submit" else {}, action, op)
        with pytest.raises(CapabilityDenied):
            await execute({"operation_id": operation}, action)
    for action in ("query", "read", "stop"):
        with pytest.raises(CapabilityDenied):
            await execute(args if action == "query" else {}, action)
    assert len(service.events()) == before

    receipt = await execute(args, "submit")
    assert receipt["state"] == "accepted" and receipt["operation_id"] == operation
    service.complete(operation)
    status = await execute({}, "query")
    assert status == receipt | {"state": "succeeded"}
    for fault in ("unknown", "mismatch"):
        service.fault(fault)
        with pytest.raises(ResultUnknown):
            await execute({}, "query")
    events = calls(service)
    assert [e["tool"] for e in events] == ["transfer", "status", "status", "status"]
    assert events[0]["arguments"] == {"quantity": 2, "operation_id": operation}
    assert all(e["arguments"] == {"operation_id": operation} for e in events[1:])
    assert sum(e["posted"] for e in events) == 1
    record("X40-query", requests=events, rejected_receipts=["unknown", "mismatch"], writes=1)


def run():
    assert __debug__
    with (
        warehouse() as peer, warehouse("jobs") as jobs, targets(peer, jobs),
        patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32)),
        environment() as (url, db, key),
        lab.client(url) as owner, lab.client(url) as member,
        psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as auth,
    ):
        root = check(owner.post("auth/setup", json=credentials("owner") | {"setup_key": key}), 201).json()
        account = check(member.post("auth/register", json=credentials("member")), 201).json()
        asyncio.run(verify(auth, member_scope(db, account), member_scope(db, root), member, peer, jobs))
        record("PASS", postgres=db.info.server_version)


if __name__ == "__main__":
    run()
