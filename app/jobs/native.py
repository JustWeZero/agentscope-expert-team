from uuid import UUID

from app import tools
from app.connectors.capabilities import CapabilityDenied, MissingFields
from app.identity import Rejected
from contracts.agents import ConnectionRef


def _authorize(turn, scope, name):
    binding = turn.tools.get(name)
    if binding is None:
        raise tools.Denied
    tools.authorize(turn, scope, binding)


async def start(turn, arguments, *, reply_id, call_id, call_path="root", step_no):
    from app.jobs import submit

    with turn.authorized() as scope:
        _authorize(turn, scope, "start_job")
        if call_path != "root":
            _authorize(turn, scope, "start_job_child")
        row = turn.db.execute(
            """SELECT definition::jsonb->'job_connection' FROM frozen_agent
               WHERE (scope_id,resource_id,version)=(%s,%s,%s) AND kind='native' AND available""",
            (scope.scope_id, int(turn.msg.resource_id), turn.msg.version),
        ).fetchone()
        if not row or not row[0]:
            raise tools.Denied
        ref = ConnectionRef.model_validate(row[0])
    try:
        return await submit.start(
            turn,
            ref,
            arguments,
            reply_id=reply_id,
            call_id=call_id,
            call_path=call_path,
            step_no=step_no,
        )
    except MissingFields as exc:
        return {"error": "missing_fields", "fields": list(exc.fields)}
    except CapabilityDenied as exc:
        raise tools.Denied from exc


def _owned(turn, scope, job_id, call_path):
    _authorize(turn, scope, "read_job")
    if call_path != "root":
        _authorize(turn, scope, "read_job_child")
    try:
        key = UUID(str(job_id))
    except ValueError:
        raise tools.Denied from None
    row = turn.db.execute(
        """SELECT state,error FROM external_job
           WHERE (scope_id,task_id,attempt_no,revision_no,call_path,job_id)=(%s,%s,%s,%s,%s,%s)
             AND receipt_id IS NOT NULL""",
        (*turn.key, turn.msg.revision_no, call_path, key),
    ).fetchone()
    if not row:
        raise tools.Denied
    return key, *row


def available(turn, scope, job_id, *, call_path="root"):
    _, state, _ = _owned(turn, scope, job_id, call_path)
    return state not in ("accepted", "running")


async def read(turn, job_id, *, call_path="root", cursor=None):
    from app.jobs import results

    with turn.authorized() as scope:
        key, state, error = _owned(turn, scope, job_id, call_path)
        if state != "succeeded":
            return {"job_id": str(key), "state": state, "error": error or state}
    try:
        page = await results.read(turn.db, scope, key, cursor=cursor)
    except Rejected as exc:
        return {"job_id": str(key), "error": exc.code, "reason": str(exc)}
    if not page["next_cursor"]:
        with turn.authorized() as scope:
            _owned(turn, scope, key, call_path)
            turn.db.execute(
                """UPDATE external_job SET delivered_at=coalesce(delivered_at,clock_timestamp())
                   WHERE job_id=%s AND result_version=%s AND read_at IS NOT NULL""",
                (key, page["version"]),
            )
    return {"kind": "job_result", "job_id": str(key), **page}
