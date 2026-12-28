"""One explicitly requested read of a deleted operation, with no task or model access."""

import argparse
import asyncio
import os
import sys
from contextlib import ExitStack
from uuid import UUID

import psycopg

from app import operations as ledger
from app.connectors import capabilities
from app.identity import Rejected
from app.storage import Scope, scoped
from contracts.agents import ConnectionRef

from . import _lookup, _query_cap


def _connect(stack, env, role):
    db = stack.enter_context(psycopg.connect(os.environ[env], autocommit=True, connect_timeout=5))
    db.execute("SET search_path = pg_catalog, public, pg_temp")
    if db.execute(
        "SELECT rolname FROM pg_roles WHERE rolname=current_user AND NOT rolsuper AND NOT rolbypassrls"
    ).fetchone() != (role,):
        raise PermissionError()
    return db


def _target(db):
    oid, = db.execute("SELECT oid FROM pg_database WHERE datname=current_database()").fetchone()
    return f"{db.info.host}:{db.info.port}/{db.info.dbname}/{oid}"


def _original(tasks, auth, original):
    sid = original.scope_id
    pin = original.binding
    with tasks.transaction():
        tasks.execute("SELECT set_config('app.scope_id',%s,true)", (str(sid),))
        row = tasks.execute(
            """SELECT m.org_id,m.workspace_id,m.principal_id,r.name,v.content_hash
               FROM membership m JOIN resource r USING(scope_id)
               JOIN resource_version v USING(scope_id,resource_id)
               WHERE (m.scope_id,r.resource_id,v.version)=(%s,%s,%s) AND m.enabled
                 AND r.kind='connection' AND r.name ~ '^mcp/[1-9][0-9]*$' AND v.revoked_at IS NULL""",
            (sid, pin.connection_id, pin.connection_version),
        ).fetchone()
    if not row:
        raise PermissionError()
    org, workspace, principal, name, digest = row
    scope = Scope(sid, org, workspace, principal)
    cid = name.removeprefix("mcp/")
    with scoped(auth, scope):
        rows = auth.execute(
            """SELECT p.draft,p.report,p.scope_id IS NULL,c->>'tool'
               FROM mcp_publication p CROSS JOIN LATERAL jsonb_array_elements(p.draft->'capabilities') c
               WHERE (org_id,workspace_id,connection_id,version)=(%s,%s,%s,%s)
                 AND (scope_id=%s OR scope_id IS NULL) AND c->>'query' IS NOT NULL
                 AND sha256(convert_to(p.report::text,'UTF8'))=%s
                 AND left(encode(sha256(convert_to(jsonb_build_array(
                     p.report->'subject',p.report->'endpoint_fingerprint',c->'tool')::text,'UTF8')),'hex'),32)::uuid=%s
                 AND left(encode(sha256(convert_to(jsonb_build_array(
                     p.draft->'credential_id',p.draft->'credential_version')::text,'UTF8')),'hex'),32)::uuid=%s""",
            (org, workspace, int(cid), pin.connection_version, sid, digest,
             pin.remote_identity_version, pin.credential_version),
        ).fetchall()
    if len(rows) != 1:
        raise PermissionError()
    draft, report, shared, name = rows[0]
    ref = ConnectionRef(origin="shared" if shared else "personal", id=cid, version=pin.connection_version,
                        tool=name, fingerprint=report["tools"][name]["fingerprint"])
    return scope, _query_cap(ref, draft, report)


def _resolve(verifier, reference):
    if reference.isascii() and reference.isdecimal():
        oid = int(reference)
        if not 0 < oid < 2**63 or str(oid) != reference:
            raise ValueError()
        return ledger.unresolved(verifier, oid)

    ref = UUID(reference)
    if str(ref) != reference.lower():
        raise ValueError()
    rows = verifier.execute(
        "SELECT operation_id FROM verification WHERE query_ref=%s LIMIT 2", (ref,)
    ).fetchall()
    if len(rows) != 1:
        return None
    original = ledger.unresolved(verifier, rows[0][0])
    if original and original.binding.query_ref == ref:
        return original
    return None


async def run(auth, tasks, verifier, reference):
    original = _resolve(verifier, reference)
    if not original or not original.binding.query_ref:
        print("无可按原号核实的记录。未访问对端。")
        return 1
    oid = original.operation_id
    scope, cap = _original(tasks, auth, original)

    def authorize():
        if _resolve(verifier, reference) != original:
            raise PermissionError()

    handle = verifier.execute(
        "SELECT remote_task,remote_context FROM a2a_verification WHERE operation_id=%s", (oid,)
    ).fetchone() if "card" in cap.report else None
    state, receipt = await _lookup(auth, scope, cap, str(oid), authorize, handle)
    evidence = ledger.Evidence(original, state, receipt)
    if ledger.verify_deleted(verifier, oid, lambda _: evidence):
        print(f"原操作 #{oid} 已核实为 {state}，已清除核实记录。")
        return 0
    print("尚未取得匹配的最终回执，或原操作已核销。")
    return 1


def main():
    parser = argparse.ArgumentParser(description="按原号核实已删除会话的未决写入。")
    parser.add_argument("operation", nargs="?", help="原数字操作号或删除时复制的核实标识 UUID")
    parser.add_argument("--database", help="经部署方确认的主机:端口/库名/库编号。不提供操作号时只显示库标识。")
    args = parser.parse_args()
    try:
        with ExitStack() as stack:
            auth = _connect(stack, "DATABASE_URL", "aet_identity")
            tasks = _connect(stack, "TASK_DATABASE_URL", "aet_tasks")
            verifier = _connect(stack, "VERIFIER_DATABASE_URL", "aet_verifier")
            target = _target(verifier)
            if _target(auth) != target or _target(tasks) != target:
                raise PermissionError()
            if args.operation is None:
                print(target)
                return 0
            if args.database != target:
                raise PermissionError()
            return asyncio.run(run(auth, tasks, verifier, args.operation))
    except (KeyError, ValueError, PermissionError, Rejected, psycopg.Error,
            capabilities.ToolFailed, capabilities.ResultUnknown):
        print("核实未完成。请检查目标库、原主体、凭据、服务与回执。请勿重复提交。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
