"""Single-tool expert adapter for the existing leased task and trial engine."""

import json
from hashlib import sha256
from uuid import uuid4

from app.connectors import capabilities
from app.gateway.policy import effective
from app.identity import Rejected
from contracts.agents import ConnectionRef
from contracts.tasks import FileRef


def preview(db, scope, ref, read_only, workspace=False):
    try:
        cap = capabilities.resolve(db, scope, ref, for_shared=workspace, read_only=read_only)
    except capabilities.CapabilityDenied:
        raise Rejected(409, "unavailable", "此能力未授权或已停用，请重新选择。") from None
    return cap.preview()


def binding(turn):
    msg = turn.msg
    return turn.db.execute(
        """SELECT ref,simulated FROM mcp_expert
           WHERE (scope_id,resource_id,version)=(%s,%s,%s)""",
        (turn.key[0], int(msg.resource_id), msg.version),
    ).fetchone()


def _inputs(turn):
    msg = turn.msg
    key = (turn.key[0], int(msg.root_id), msg.revision_no)
    message, = turn.db.execute(
        "SELECT message FROM revision WHERE (scope_id,root_id,revision_no)=(%s,%s,%s)",
        key,
    ).fetchone()
    files = tuple(
        FileRef(file_id=str(fid), version=version)
        for fid, version in turn.db.execute(
            """SELECT f.file_id,f.version FROM input_file f JOIN input_draft d USING(scope_id,draft_id)
               WHERE (scope_id,d.root_id,d.revision_no,d.resource_id,d.version)=(%s,%s,%s,%s,%s)
                 AND f.ordinal IS NOT NULL ORDER BY f.ordinal""",
            (*key, int(msg.resource_id), msg.version),
        )
    )
    arguments = json.loads(message)
    if not isinstance(arguments, dict) or "files" in arguments:
        raise capabilities.CapabilityDenied()
    if files:
        arguments["files"] = [item.model_dump() for item in files]
    return arguments, files


def _check(turn, scope, ref):
    policy = effective(turn.db, turn.msg)
    if policy.delegated or not policy.permits(ref.tool):
        raise capabilities.CapabilityDenied()
    if not turn.db.execute(
        """SELECT available FROM preset_release
           WHERE (scope_id,resource_id,version)=(%s,%s,%s) AND available""",
        (scope.scope_id, int(turn.msg.resource_id), turn.msg.version),
    ).fetchone():
        raise capabilities.CapabilityDenied()
    return capabilities.resolve(turn.db, scope, ref, read_only=policy.read_only)


def _seal(turn, request_id, result):
    body = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    turn.db.execute(
        """UPDATE mcp_invocation SET response_hash=sha256(convert_to(%s,'UTF8'))
           WHERE (scope_id,task_id,attempt_no,lease_epoch,request_id)=(%s,%s,%s,%s,%s)""",
        (body, *turn.key, turn.epoch, request_id),
    )
    turn.db.execute(
        """WITH added AS (
            INSERT INTO event(scope_id,task_id,attempt_no,lease_epoch,kind)
            VALUES (%s,%s,%s,%s,'task.done') RETURNING scope_id,task_id,attempt_no,event_id
        ) INSERT INTO expert_output(scope_id,task_id,attempt_no,event_id,body,final_request_id,mcp_request_id)
          SELECT added.*,%s,%s,%s FROM added""",
        (*turn.key, turn.epoch, body, request_id, request_id),
    )
    turn.close("done")


async def execute(turn, frozen):
    ref = ConnectionRef.model_validate(frozen[0])
    simulated = frozen[1]
    request_id = uuid4()
    try:
        with turn.authorized() as scope:
            cap = _check(turn, scope, ref)
            args, files = _inputs(turn)
            cap.prepare(args, files=files)
        digest = sha256(json.dumps(args, sort_keys=True).encode()).digest()

        def authorize():
            with turn.authorized() as active:
                if _check(turn, active, ref) != cap or _inputs(turn) != (args, files):
                    raise capabilities.CapabilityDenied()
                if not turn.db.execute(
                    """INSERT INTO mcp_invocation(scope_id,task_id,attempt_no,lease_epoch,request_id,request_hash)
                       VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    (*turn.key, turn.epoch, request_id, digest),
                ).rowcount:
                    raise capabilities.ResultUnknown()

        if simulated:
            authorize()
            result = {"simulated": True, "validated_fields": sorted(args)}
        else:
            result = await capabilities.invoke(
                turn.db, scope, ref, args, authorize=authorize, files=files
            )
        with turn.authorized() as active:
            _check(turn, active, ref)
            _seal(turn, request_id, result)
        return "done"
    except capabilities.ResultUnknown:
        return "tool_unknown"
    except (ValueError, capabilities.CapabilityDenied, capabilities.ToolFailed):
        return "tool_denied"
