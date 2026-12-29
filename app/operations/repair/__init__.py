from uuid import UUID

from fastapi import APIRouter, Request
from psycopg.types.json import Jsonb

from app.connectors import capabilities, mcp, security
from app.identity import Rejected
from app.jobs.throttle import verification
from app.jobs import adopt, results, state
from app.jobs.cancel import TERMINAL, reconcile_late, session
from app.jobs.submit import DEADLINE_SECONDS, INITIAL_DELAY_SECONDS
from app.storage import scoped
from contracts.jobs import Status, valid_remote_id


def pending():
    return Rejected(409, "receipt_unconfirmed", "原操作仍待核实。")


def _ready(db, job_id):
    if not db.execute("SELECT job_repair_ready(%s)", (job_id,)).fetchone()[0]:
        raise Rejected(409, "batch_pending", "同批调用仍有未决项，原回执保持待核实。")


def _source(db, scope, job_id):
    job = results.load(db, scope, job_id)
    _ready(db, job_id)
    original = db.execute(
        "SELECT observation FROM operation_status WHERE (scope_id,operation_id)=(%s,%s)",
        (scope.scope_id, job.operation_id),
    ).fetchone()
    if job.state == "prepared" or original == ("prepared",):
        raise Rejected(409, "operation_not_sent", "原操作尚未发出，可由原任务继续处理。")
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
    return job, cap


def _saved(db, job):
    row = db.execute(
        """SELECT receipt_id,coalesce(late_state,state),cancel_state FROM external_job WHERE job_id=%s""",
        (job.job_id,),
    ).fetchone()
    return {
        "job_id": job.job_id,
        "operation_id": str(job.operation_id),
        "receipt_id": row[0],
        "state": row[1],
        "cancel_state": row[2],
    }


async def repair(db, scope, job_id, recheck):
    with scoped(db, scope):
        job, cap = _source(db, scope, job_id)
        saved = _saved(db, job)
        if saved["state"] in TERMINAL:
            db.execute("SELECT repair_job_operation(%s,%s,gen_random_uuid())", (job_id, saved["state"]))
            return saved

    def authorize():
        recheck()
        with scoped(db, scope):
            current, current_cap = _source(db, scope, job_id)
            if (current.remote_id, current_cap) != (job.remote_id, cap):
                raise pending()

    try:
        async with verification(db, job.ref.id):
            result = await mcp.invoke(
                db,
                scope,
                job.ref,
                {},
                action="query",
                operation_id=str(job.operation_id),
                authorize=authorize,
            )
        if job.remote_id is None and result.get("state") != "accepted" and valid_remote_id(result.get("id")):
            observed = Status.from_reply(result, str(job.operation_id), result["id"])
        else:
            observed = Status.from_reply(result, str(job.operation_id), job.remote_id)
    except (
        capabilities.CapabilityDenied,
        capabilities.ToolFailed,
        capabilities.ResultUnknown,
        security.SecurityError,
        ValueError,
    ):
        raise pending() from None

    recheck()
    with scoped(db, scope):
        current, binding = _source(db, scope, job_id)
        if binding != cap:
            raise results.unavailable()
        if current.remote_id is None:
            data = state.pack(job_id, "receipt" if observed.state == "accepted" else "late", observed.data)
            if observed.state == "accepted":
                db.execute(
                    "SELECT repair_job_acceptance(%s,%s,%s,%s,%s)",
                    (job_id, data, Jsonb(observed.remote_id), DEADLINE_SECONDS, INITIAL_DELAY_SECONDS),
                )
            elif observed.state in TERMINAL:
                db.execute(
                    "SELECT repair_job_unconfirmed(%s,%s,%s,%s)",
                    (job_id, data, Jsonb(observed.remote_id), observed.state),
                )
        elif current.remote_id == observed.remote_id and observed.state in TERMINAL:
            state.observe(db, job_id, observed.state, observed.data)
            reconcile_late(db, job_id, observed)
        saved = _saved(db, current)
        if saved["state"] in TERMINAL:
            db.execute("SELECT repair_job_operation(%s,%s,gen_random_uuid())", (job_id, saved["state"]))
        return saved


def routes(connect, current_identity):
    router = APIRouter(prefix="/api/v1")

    @router.post("/jobs/{job_id}/repair")
    async def original_operation(request: Request, job_id: UUID):
        with session(connect, current_identity, request) as (db, scope, recheck):
            return await repair(db, scope, job_id, recheck)

    @router.post("/operations/receipts/{receipt_id}/repair")
    async def original_receipt(request: Request, receipt_id: UUID, body: adopt.Pointer):
        with session(connect, current_identity, request) as (db, scope, recheck):
            with scoped(db, scope):
                record, _, ordinary = adopt.lock_authorized_receipt(db, scope, receipt_id, body)
                if ordinary and record.state is None:
                    raise Rejected(409, "receipt_not_adopted", "请先接管原回执。")
            return await repair(db, scope, record.job_id, recheck)

    return router
