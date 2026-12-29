from dataclasses import dataclass
from hashlib import sha256
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from psycopg.errors import NoDataFound
from psycopg.types.json import Jsonb

from app import operations as ledger
from app.connectors import capabilities, mcp, security
from app.gateway.policy import current_plan, effective
from app.jobs import state
from app.runner.recovery import UnknownOperation
from app.storage import scoped
from contracts.agents import ConnectionRef
from contracts.jobs import Status
from contracts.tools.mcp import payload

DEADLINE_SECONDS = 900
INITIAL_DELAY_SECONDS = 2


@dataclass(frozen=True)
class Submission:
    id: UUID
    operation_id: int
    receipt_id: UUID | None
    state: str
    ref: dict
    arguments: bytes

    def handle(self) -> dict:
        return {
            "kind": "job_handle",
            "job_id": str(self.id),
            "operation_id": str(self.operation_id),
            "receipt_id": str(self.receipt_id),
            "state": "accepted",
        }


def _resolve(turn, scope, ref):
    policy = effective(turn.db, turn.msg)
    if (
        policy.read_only
        or not policy.permits("start_job", native=True)
        or not current_plan(turn)
        or ref.origin == "package"
    ):
        raise capabilities.CapabilityDenied("当前任务不能提交作业。")
    cap = mcp.resolve(turn.db, scope, ref)
    if cap.read_only or "query" not in cap.actions or "card" in cap.report:
        raise capabilities.CapabilityDenied("请选择支持异步作业的 MCP 工具。")
    return cap


def _register(turn, cap, arguments, request, key, business_key):
    db = turn.db
    ref = cap.ref.model_dump(mode="json")
    row = db.execute(
        """SELECT job_id,operation_id,receipt_id,state,ref,arguments FROM external_job
           WHERE (scope_id,task_id,revision_no,call_path,reply_id,call_id)=(%s,%s,%s,%s,%s,%s)""",
        key,
    ).fetchone()
    if row:
        job = Submission(*row)
        _, outbound = cap.prepare(arguments, operation_id=str(job.operation_id))
        if job.ref != ref or state.unpack(job.id, "arguments", job.arguments) != outbound:
            raise capabilities.CapabilityDenied("作业参数与原调用不一致。")
        return job

    try:
        (operation_id,) = db.execute(
            "SELECT issue_job_intent(%s,%s,%s,%s,%s)",
            (*turn.key[:2], Jsonb(ref), business_key, sha256(request).digest()),
        ).fetchone()
    except NoDataFound:
        raise capabilities.CapabilityDenied("当前任务未获准使用此作业工具。") from None
    job_id = uuid4()
    _, outbound = cap.prepare(arguments, operation_id=str(operation_id))
    row = db.execute(
        """INSERT INTO external_job(
               job_id,scope_id,task_id,revision_no,call_path,reply_id,call_id,root_id,attempt_no,
               operation_id,connection_id,connection_version,ref,credential_id,credential_version,
               subject,endpoint_fingerprint,arguments
           ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           RETURNING job_id,operation_id,receipt_id,state,ref,arguments""",
        (
            job_id,
            *key,
            int(turn.msg.root_id),
            turn.msg.attempt_no,
            operation_id,
            int(cap.ref.id),
            cap.ref.version,
            Jsonb(ref),
            cap.credential_id,
            cap.credential_version,
            cap.subject,
            cap.endpoint_fingerprint,
            state.pack(job_id, "arguments", outbound),
        ),
    ).fetchone()
    return Submission(*row)


def _accept(db, job, operation, received: Status):
    with scoped(db, operation.scope):
        changed = db.execute(
            """UPDATE external_job
               SET state='accepted', receipt=%s, receipt_id=%s, remote_id=%s,
                   accepted_at=now, deadline_at=now+make_interval(secs=>%s),
                   next_poll_at=now+make_interval(secs=>%s),
                   callback_seq=CASE WHEN hint_remote_id=%s THEN greatest(callback_seq,hint_seq) ELSE callback_seq END,
                   hint_remote_id=NULL, hint_seq=0
               FROM (SELECT clock_timestamp() AS now) stamp
               WHERE job_id=%s AND state='sending'
               RETURNING job_id,operation_id,receipt_id,state,ref,arguments""",
            (
                state.pack(job.id, "receipt", received.data),
                uuid4(),
                Jsonb(received.remote_id),
                DEADLINE_SECONDS,
                INITIAL_DELAY_SECONDS,
                Jsonb(received.remote_id),
                job.id,
            ),
        ).fetchone()
        if not changed:
            raise UnknownOperation()
        ledger.observe_scoped(db, operation, ledger.Evidence(operation, "accepted"))
        return Submission(*changed).handle()


def _unknown(db, job, operation):
    with scoped(db, operation.scope):
        if db.execute(
            """UPDATE external_job SET state='unknown',error='submission_unconfirmed'
               WHERE job_id=%s AND state='sending'""",
            (job.id,),
        ).rowcount:
            ledger.observe_scoped(db, operation, ledger.Evidence(operation, "unknown"))


async def start(
    turn,
    ref: ConnectionRef,
    arguments: dict,
    *,
    reply_id: str,
    call_id: str,
    call_path: str = "root",
    step_no: int,
) -> dict:
    """Replays return the same receipt handle. Only a committed send grant permits MCP I/O."""
    key = (*turn.key[:2], turn.msg.revision_no, call_path, reply_id, call_id)
    business_key = uuid5(NAMESPACE_URL, "aet:external-job:" + payload(key).decode())
    try:
        request = payload(arguments)
    except ValueError:
        raise capabilities.CapabilityDenied("作业参数无效。") from None
    with turn.authorized() as scope:
        cap = _resolve(turn, scope, ref)
        job = _register(turn, cap, arguments, request, key, business_key)
        if job.receipt_id is not None:
            return job.handle()
        if job.state != "prepared":
            raise UnknownOperation()

    record = ledger.prepare(turn.db, turn.holder, turn.ticket, business_key, step_no, call_path)
    if record.observation != "prepared":
        raise UnknownOperation()
    operation = record.operation
    sent = False

    def authorize():
        nonlocal sent
        with turn.authorized() as active:
            if _resolve(turn, active, ref) != cap:
                raise capabilities.CapabilityDenied("作业工具授权已变化。")
            if ledger.mark_sending(turn.db, active, turn.msg, operation, step_no, request, call_path):
                raise UnknownOperation()
            if (
                turn.db.execute(
                    "UPDATE external_job SET state='sending' WHERE job_id=%s AND state='prepared'",
                    (job.id,),
                ).rowcount
                != 1
            ):
                raise UnknownOperation()
        sent = True

    try:
        data = await mcp.invoke(
            turn.db,
            scope,
            ref,
            arguments,
            authorize=authorize,
            operation_id=str(job.operation_id),
        )
        received = Status.from_reply(data, str(job.operation_id))
    except (capabilities.ResultUnknown, capabilities.ToolFailed, security.SecurityError, ValueError) as exc:
        if not sent:
            raise capabilities.CapabilityDenied("作业发送前检查失败。") from exc
        _unknown(turn.db, job, operation)
        raise UnknownOperation() from exc
    return _accept(turn.db, job, operation, received)
