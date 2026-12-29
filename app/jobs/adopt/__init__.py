from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Query, Request
from psycopg.types.json import Jsonb
from pydantic import Field

from app.connectors import capabilities, mcp, security
from app.identity import Rejected
from app.jobs import state
from app.jobs.cancel import session
from app.jobs.submit import DEADLINE_SECONDS, INITIAL_DELAY_SECONDS
from app.storage import scoped
from contracts.agents import ConnectionRef
from contracts.jobs import Status
from contracts.tasks import Id, Version, Wire


class Pointer(Wire):
    pointer: Literal["/id"]
    root_id: Id
    task_id: Id
    revision_no: Version
    attempt_no: Version
    ref: ConnectionRef


class Adoption(Pointer):
    receipt_id: UUID = Field(strict=False)


@dataclass(frozen=True)
class Receipt:
    receipt_id: UUID
    job_id: UUID
    operation_id: int
    root_id: int
    task_id: int
    revision_no: int
    attempt_no: int
    ref: dict
    credential_id: int
    credential_version: int
    subject: str
    endpoint_fingerprint: str
    sealed: bytes | None
    state: str | None
    saved_at: datetime


def missing():
    return Rejected(404, "receipt_not_found", "找不到与原运行、任务版本及工具绑定匹配的回执。")


def save(db, operation, cap, arguments, request_id, result):
    """The caller holds the original scope and has authenticated the MCP response."""
    proof = Status.from_reply(result, str(operation.operation_id))
    if "query" not in cap.actions:
        raise ValueError("job receipt needs an original query route")
    sealed = state.pack(
        request_id,
        "mcp-acceptance",
        {
            "scope": operation.scope.scope_id,
            "receipt": proof.data,
            "arguments": dict(arguments, operation_id=str(operation.operation_id)),
        },
    )
    row = db.execute(
        """INSERT INTO mcp_job_receipt(scope_id,task_id,operation_id,attempt_no,receipt_id,job_id,sealed)
           SELECT h.scope_id,h.task_id,h.operation_id,m.attempt_no,m.request_id,%s,%s
           FROM mcp_trace h JOIN mcp_invocation m USING (scope_id,task_id)
           WHERE (h.scope_id,h.task_id,h.operation_id,m.request_id)=(%s,%s,%s,%s)
             AND h.ref=%s AND (h.credential_id,h.credential_version,h.subject,h.endpoint_fingerprint)
                 =(%s,%s,%s,%s) AND m.request_hash=%s
           ON CONFLICT(operation_id) DO NOTHING RETURNING receipt_id""",
        (
            uuid4(),
            sealed,
            operation.scope.scope_id,
            operation.task_id,
            operation.operation_id,
            request_id,
            Jsonb(cap.ref.model_dump(mode="json")),
            cap.credential_id,
            cap.credential_version,
            cap.subject,
            cap.endpoint_fingerprint,
            operation.request_hash,
        ),
    ).fetchone()
    if row is not None:
        return row[0]
    previous = db.execute(
        "SELECT receipt_id,sealed FROM mcp_job_receipt WHERE operation_id=%s",
        (operation.operation_id,),
    ).fetchone()
    if previous and previous[0] == request_id:
        if state.unpack(request_id, "mcp-acceptance", previous[1]) == state.unpack(
            request_id, "mcp-acceptance", sealed
        ):
            return request_id
    raise ValueError("unverified or conflicting MCP receipt")


def _receipts(db, scope, *, root_id=None, task_id=None, receipt_id=None):
    return [
        Receipt(*row)
        for row in db.execute(
            """SELECT s.receipt_id,s.job_id,s.operation_id,h.root_id,h.task_id,h.revision_no,s.attempt_no,
                  h.ref,h.credential_id,h.credential_version,h.subject,h.endpoint_fingerprint,
                  s.sealed,j.state,s.saved_at
           FROM mcp_job_receipt s JOIN mcp_trace h USING(scope_id,task_id,operation_id)
           JOIN root_task r USING(scope_id,root_id,revision_no)
           JOIN task t USING(scope_id,task_id,root_id,revision_no,attempt_no)
           LEFT JOIN external_job j ON (j.scope_id,j.operation_id)=(s.scope_id,s.operation_id)
           WHERE s.scope_id=%s AND r.state<>'cancelled' AND t.state<>'cancelled'
             AND (%s::bigint IS NULL OR h.root_id=%s) AND (%s::bigint IS NULL OR h.task_id=%s)
             AND (%s::uuid IS NULL OR s.receipt_id=%s)
           ORDER BY s.saved_at,s.receipt_id""",
            (scope.scope_id, root_id, root_id, task_id, task_id, receipt_id, receipt_id),
        )
    ]


def _native_receipt(db, scope, receipt_id):
    row = db.execute(
        """SELECT j.receipt_id,j.job_id,j.operation_id,j.root_id,j.task_id,j.revision_no,j.attempt_no,
                  j.ref,j.credential_id,j.credential_version,j.subject,j.endpoint_fingerprint,
                  j.receipt,j.state,j.accepted_at
           FROM external_job j JOIN root_task r USING(scope_id,root_id,revision_no)
           JOIN task t USING(scope_id,task_id,root_id,revision_no,attempt_no)
           WHERE j.scope_id=%s AND j.receipt_id=%s AND r.state<>'cancelled' AND t.state<>'cancelled'""",
        (scope.scope_id, receipt_id),
    ).fetchone()
    return Receipt(*row) if row else None


def authorize(db, scope, record, *, native=False):
    ref = ConnectionRef.model_validate(record.ref)
    if native:
        allowed = db.execute("SELECT job_result_allowed(%s)", (record.job_id,)).fetchone()[0]
    else:
        allowed = db.execute("SELECT mcp_job_adoption_allowed(%s)", (record.receipt_id,)).fetchone()[0]
    if not allowed:
        raise Rejected(403, "receipt_forbidden", "原任务、业务工具或凭据授权已变化。")
    try:
        cap = mcp.resolve(db, scope, ref)
    except (capabilities.CapabilityDenied, security.SecurityError):
        raise Rejected(403, "receipt_forbidden", "原任务、业务工具或凭据授权已变化。") from None
    if (cap.credential_id, cap.credential_version, cap.subject, cap.endpoint_fingerprint) != (
        record.credential_id,
        record.credential_version,
        record.subject,
        record.endpoint_fingerprint,
    ):
        raise Rejected(403, "receipt_forbidden", "原任务、业务工具或凭据授权已变化。")
    return cap


def lock_authorized_receipt(db, scope, receipt_id, pointer):
    original = _receipts(db, scope, receipt_id=receipt_id)
    record = original[0] if original else _native_receipt(db, scope, receipt_id)
    if not record or (
        (record.root_id, record.task_id, record.revision_no, record.attempt_no, record.ref)
        != (
            int(pointer.root_id),
            int(pointer.task_id),
            pointer.revision_no,
            pointer.attempt_no,
            pointer.ref.model_dump(mode="json"),
        )
    ):
        raise missing()
    if not db.execute(
        """SELECT 1 FROM task t JOIN root_task r USING(scope_id,root_id,revision_no)
           WHERE (t.scope_id,t.task_id,t.root_id,t.revision_no,t.attempt_no)=(%s,%s,%s,%s,%s)
             AND r.state<>'cancelled' AND t.state<>'cancelled' FOR SHARE OF t,r""",
        (scope.scope_id, record.task_id, record.root_id, record.revision_no, record.attempt_no),
    ).fetchone():
        raise missing()
    return record, authorize(db, scope, record, native=not original), bool(original)


def handle(record, observed):
    return {
        "kind": "job_handle",
        "job_id": record.job_id,
        "operation_id": str(record.operation_id),
        "receipt_id": record.receipt_id,
        "state": observed,
    }


def adopt(db, scope, body):
    record, cap, original = lock_authorized_receipt(db, scope, body.receipt_id, body)
    if not original:
        Status.from_reply(state.unpack(record.job_id, "receipt", record.sealed), str(record.operation_id))
        return handle(record, record.state)
    data = state.unpack(record.receipt_id, "mcp-acceptance", record.sealed)
    if data["scope"] != scope.scope_id:
        raise missing()
    proof = Status.from_reply(data["receipt"], str(record.operation_id))
    row = db.execute(
        """INSERT INTO external_job (
               job_id,scope_id,root_id,task_id,revision_no,attempt_no,reply_id,call_id,
               operation_id,connection_id,connection_version,ref,credential_id,credential_version,
               subject,endpoint_fingerprint,arguments,receipt,receipt_id,remote_id,state,
               accepted_at,deadline_at,next_poll_at
           ) VALUES (%s,%s,%s,%s,%s,%s,%s,'mcp',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'accepted',
                     %s,%s+make_interval(secs=>%s),clock_timestamp()+make_interval(secs=>%s))
           ON CONFLICT(operation_id) DO NOTHING RETURNING state""",
        (
            record.job_id,
            scope.scope_id,
            record.root_id,
            record.task_id,
            record.revision_no,
            record.attempt_no,
            str(record.receipt_id),
            record.operation_id,
            int(cap.ref.id),
            cap.ref.version,
            Jsonb(record.ref),
            record.credential_id,
            record.credential_version,
            record.subject,
            record.endpoint_fingerprint,
            state.pack(record.job_id, "arguments", data["arguments"]),
            state.pack(record.job_id, "receipt", proof.data),
            record.receipt_id,
            Jsonb(proof.remote_id),
            record.saved_at,
            record.saved_at,
            DEADLINE_SECONDS,
            INITIAL_DELAY_SECONDS,
        ),
    ).fetchone()
    if row is None:
        row = db.execute("SELECT state FROM external_job WHERE job_id=%s", (record.job_id,)).fetchone()
    return handle(record, row[0])


def routes(connect, current_identity):
    router = APIRouter(prefix="/api/v1/jobs")

    @router.get("/receipts")
    def listing(request: Request, root_id: Id = Query(), task_id: Id | None = Query(default=None)):
        with (
            session(connect, current_identity, request, "root_id", "task_id") as (db, scope, _),
            scoped(db, scope),
        ):
            return {
                "receipts": [
                    {
                        "receipt_id": r.receipt_id,
                        "pointer": "/id",
                        "root_id": str(r.root_id),
                        "task_id": str(r.task_id),
                        "attempt_no": r.attempt_no,
                        "revision_no": r.revision_no,
                        "ref": r.ref,
                        "saved_at": r.saved_at,
                    }
                    for r in _receipts(db, scope, root_id=root_id, task_id=task_id)
                    if r.state is None
                    and db.execute("SELECT mcp_job_adoption_allowed(%s)", (r.receipt_id,)).fetchone()[0]
                ]
            }

    @router.post("/adopt")
    def acceptance(request: Request, body: Adoption):
        with session(connect, current_identity, request) as (db, scope, _), scoped(db, scope):
            try:
                return adopt(db, scope, body)
            except ValueError:
                raise missing() from None

    return router
