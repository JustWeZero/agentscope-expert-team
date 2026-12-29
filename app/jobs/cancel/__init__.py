from contextlib import contextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.connectors import capabilities, mcp, security
from app.identity import Rejected
from app.jobs import results, state
from app.storage import scoped
from contracts.jobs import Status, matches_remote_id
from contracts.tasks import Id

LIVE = ("accepted", "running")
TERMINAL = ("succeeded", "failed", "remote_cancelled")


@contextmanager
def session(connect, authenticate, request, *allowed):
    params = request.query_params
    if set(params).difference(allowed) or len(params.multi_items()) != len(params):
        raise Rejected(422, "invalid_input", "请检查查询参数。")
    with connect() as auth, connect("TASK_DATABASE_URL") as db:
        scope = authenticate(auth, request).scope

        def recheck():
            if authenticate(auth, request).scope != scope:
                raise Rejected(403, "forbidden", "当前身份或空间已变化。")

        try:
            yield db, scope, recheck
        except PermissionError:
            raise Rejected(403, "forbidden", "当前空间已不可用。") from None


def status(db, scope, *, root_id=None, task_id=None, job_id=None, waiting=False):
    with db.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """SELECT j.job_id,j.root_id::text,j.task_id::text,j.revision_no,j.attempt_no,
                      j.operation_id::text,j.result_version,j.state,j.accepted_at,j.observed_at,
                      CASE WHEN j.state IN ('succeeded','failed','remote_cancelled') THEN j.completed_at END AS completed_at,
                      j.deadline_at,j.cancel_state,j.cancel_at,j.late_state,j.late_at,
                      j.state IN ('prepared','sending','unknown','accepted','running') AS can_stop,
                      CASE WHEN j.state IN ('accepted','running') AND j.cancel_state IS NULL
                                AND j.deadline_at>statement_timestamp()
                           THEN job_cancel_allowed(j.job_id) ELSE false END AS can_cancel
               FROM external_job j JOIN root_task r USING(scope_id,root_id,revision_no)
               WHERE j.scope_id=%s AND (%s::bigint IS NULL OR j.root_id=%s)
                 AND (%s::bigint IS NULL OR j.task_id=%s) AND (%s::uuid IS NULL OR j.job_id=%s)
                 AND (NOT %s OR EXISTS (
                     SELECT FROM question q
                     WHERE (q.scope_id,q.root_id,q.revision_no)=(j.scope_id,j.root_id,j.revision_no)
                       AND q.recipient_id=%s AND q.answer IS NULL AND q.closed_at IS NULL))
               ORDER BY j.created_at,j.job_id""",
            (scope.scope_id, root_id, root_id, task_id, task_id, job_id, job_id, waiting, scope.principal_id),
        ).fetchall()
    if job_id is not None:
        if not rows:
            raise results.missing()
        return rows[0]
    return rows


def stop(db, scope, job_id):
    status(db, scope, job_id=job_id)
    db.execute("SELECT stop_job_tracking(%s)", (job_id,))
    return status(db, scope, job_id=job_id)


def _binding(db, scope, job):
    if not db.execute("SELECT job_cancel_allowed(%s)", (job.job_id,)).fetchone()[0]:
        raise Rejected(409, "job_cancel_unavailable", "此作业当前不能请求远端取消。")
    try:
        cap = mcp.resolve(db, scope, job.ref)
    except (capabilities.CapabilityDenied, security.SecurityError):
        raise results.unavailable() from None
    if (cap.credential_id, cap.credential_version, cap.subject, cap.endpoint_fingerprint) != (
        job.credential_id,
        job.credential_version,
        job.subject,
        job.endpoint_fingerprint,
    ):
        raise results.unavailable()
    return cap


def reconcile_late(db, job_id, observation: Status) -> bool:
    """Record trusted terminal evidence without replacing the local terminal state."""
    if observation.state not in TERMINAL:
        return False
    return db.execute(
        "SELECT record_late_job(%s,%s,%s,%s,%s)",
        (
            job_id,
            observation.state,
            observation.data["operation_id"],
            Jsonb(observation.remote_id),
            state.pack(job_id, "late", observation.data),
        ),
    ).fetchone()[0]


async def request_cancel(db, scope, job_id, recheck):
    with scoped(db, scope):
        current = status(db, scope, job_id=job_id)
        if current["cancel_state"]:
            return current
        if not current["can_cancel"]:
            raise Rejected(409, "job_cancel_unavailable", "此作业当前不能请求远端取消。")
        job = results.load(db, scope, job_id)
        binding = _binding(db, scope, job)
    sent = False

    def authorize():
        nonlocal sent
        recheck()
        with scoped(db, scope):
            current = results.load(db, scope, job_id)
            if _binding(db, scope, current) != binding:
                raise results.unavailable()
            if not db.execute("SELECT mark_job_cancel(%s)", (job_id,)).fetchone()[0]:
                raise Rejected(409, "job_cancel_unavailable", "作业状态已变化，请刷新。")
        sent = True

    observation = acknowledged = None
    try:
        reply = await mcp.invoke(
            db,
            scope,
            job.ref,
            {},
            authorize=authorize,
            action="stop",
            operation_id=str(job.operation_id),
        )
        if (
            reply.get("state") == "stop_requested"
            and reply.get("operation_id") == str(job.operation_id)
            and matches_remote_id(reply.get("id"), job.remote_id)
        ):
            acknowledged = reply
        elif reply.get("state") == "remote_cancelled":
            observation = Status.from_reply(reply, str(job.operation_id), job.remote_id)
            acknowledged = observation.data
    except Rejected:
        if sent:
            raise
        with scoped(db, scope):
            existing = status(db, scope, job_id=job_id)
            if existing["cancel_state"]:
                return existing
        raise
    except (
        capabilities.CapabilityDenied,
        capabilities.ToolFailed,
        capabilities.ResultUnknown,
        security.SecurityError,
        ValueError,
    ):
        if not sent:
            raise Rejected(409, "job_cancel_unavailable", "无法核实原连接和取消权限。") from None
    with scoped(db, scope):
        if acknowledged:
            db.execute(
                """UPDATE external_job SET cancel_state=%s, cancel_receipt=%s,
                       cancel_at=clock_timestamp() WHERE job_id=%s AND cancel_state='sending'""",
                (
                    "confirmed" if observation else "requested",
                    state.pack(job_id, "cancel", acknowledged),
                    job_id,
                ),
            )
        else:
            db.execute(
                "UPDATE external_job SET cancel_state='unconfirmed' WHERE job_id=%s AND cancel_state='sending'",
                (job_id,),
            )
        if observation:
            state.observe(db, job_id, "remote_cancelled", observation.data)
            reconcile_late(db, job_id, observation)
    recheck()
    with scoped(db, scope):
        return status(db, scope, job_id=job_id)


def routes(connect, current_identity):
    router = APIRouter(prefix="/api/v1/jobs")

    @router.get("")
    def listing(
        request: Request,
        root_id: Annotated[Id | None, Query()] = None,
        task_id: Annotated[Id | None, Query()] = None,
        waiting: bool = False,
    ):
        with (
            session(connect, current_identity, request, "root_id", "task_id", "waiting") as (db, scope, _),
            scoped(db, scope),
        ):
            return {"jobs": status(db, scope, root_id=root_id, task_id=task_id, waiting=waiting)}

    @router.post("/{job_id}/stop")
    def stop_tracking(request: Request, job_id: UUID):
        with session(connect, current_identity, request) as (db, scope, _), scoped(db, scope):
            return stop(db, scope, job_id)

    @router.post("/{job_id}/cancel")
    async def cancel_remote(request: Request, job_id: UUID):
        with session(connect, current_identity, request) as (db, scope, recheck):
            return await request_cancel(db, scope, job_id, recheck)

    return router
