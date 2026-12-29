import json
from datetime import datetime
from uuid import UUID

from psycopg.pq import TransactionStatus

from app.credentials import seal, unseal


def pack(job_id: UUID, field: str, value: dict) -> bytes:
    return seal(json.dumps(value, ensure_ascii=False, allow_nan=False), f"job:{job_id}:{field}")


def unpack(job_id: UUID, field: str, blob: bytes) -> dict:
    return json.loads(unseal(blob, f"job:{job_id}:{field}"))


def _timestamp(value):
    if isinstance(value, str):
        try:
            instant = datetime.fromisoformat(value)
            if instant.tzinfo is not None:
                return instant
        except ValueError:
            return None
    return None


def observe(db, job_id, state: str, data: dict, *, error=None, poll_token=None) -> bool:
    """The winning observer commits the job and original operation together."""
    if state not in {"running", "succeeded", "failed", "remote_cancelled", "timed_out", "stopped"}:
        raise ValueError("invalid observation")
    if db.info.transaction_status != TransactionStatus.INTRANS:
        raise RuntimeError("observation requires a scoped transaction")
    row = db.execute(
        """SELECT remote_id,operation_id,poll_token,deadline_at<=clock_timestamp(),receipt
           FROM external_job WHERE job_id=%s AND state IN ('accepted','running') FOR UPDATE""",
        (job_id,),
    ).fetchone()
    if not row or poll_token is not None and row[2] != poll_token:
        return False
    remote_id, operation_id, _, expired, receipt = row
    local = state in ("timed_out", "stopped")
    if not local and (
        type(data.get("id")) is not type(remote_id)
        or data["id"] != remote_id
        or data.get("operation_id") != str(operation_id)
    ):
        return False
    remote_terminal = not local and state != "running"
    if expired and not local:
        state, error, local = "timed_out", "deadline_exceeded", True
    completed_at = _timestamp(data.get("completed_at")) if remote_terminal and not local else None
    expires = None
    if state == "succeeded":
        value = data.get("expires_at") or unpack(job_id, "receipt", receipt).get("expires_at")
        expires = _timestamp(value)
    db.execute(
        """UPDATE external_job SET state=%s,observation=%s,observed_at=clock_timestamp(),
               completed_at=%s,error=%s,result_expires_at=%s,
               prefetch_after=%s::timestamptz-interval '5 minutes' WHERE job_id=%s""",
        (
            state,
            None if local else pack(job_id, "observation", data),
            completed_at,
            error,
            expires,
            expires,
            job_id,
        ),
    )
    if state != "running":
        db.execute("SELECT job_observation(%s,%s)", (job_id, state))
    if remote_terminal and local:
        from app.jobs.cancel import reconcile_late
        from contracts.jobs import Status

        reconcile_late(db, job_id, Status.from_reply(data, str(operation_id), remote_id))
        return False
    return True
