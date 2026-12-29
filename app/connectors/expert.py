"""Single-tool expert adapter for the existing leased task and trial engine."""

import json
from hashlib import sha256
from uuid import uuid4

from app.connectors import capabilities, mcp
from app.gateway.policy import current_plan, effective
from app.identity import Rejected
from contracts.agents import ConnectionRef
from contracts.tasks import FileRef


def preview(db, scope, ref, read_only, workspace=False):
    if not isinstance(ref, ConnectionRef):
        raise Rejected(409, "mapping_required", "请在资源与限制中检测并绑定一个单项工具。")
    try:
        cap = mcp.resolve(db, scope, ref, for_shared=workspace, read_only=read_only)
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


def _inputs(turn, fields, delegated):
    msg = turn.msg
    key = (turn.key[0], int(msg.root_id), msg.revision_no)
    if delegated:
        # The supervisor instruction, root message, history and files are never forwarded.
        row = turn.db.execute(
            """SELECT s.inputs,p.definition->'team'->'common_conditions'
               FROM delegation_step s JOIN delegated_tools d
                 ON (d.scope_id,d.target_id)=(s.scope_id,s.task_id)
               JOIN supervisor_plan p ON (p.scope_id,p.task_id)=(d.scope_id,d.source_id)
               JOIN task parent ON (parent.scope_id,parent.task_id)=(p.scope_id,p.task_id)
               JOIN preset_release current_parent ON (current_parent.scope_id,current_parent.resource_id,current_parent.version)
                 =(parent.scope_id,parent.resource_id,parent.version) AND current_parent.available
               JOIN LATERAL pinned_candidates(p.scope_id,p.task_id) c
                 ON (c.scope_id,c.task_id)=(p.scope_id,p.task_id)
               WHERE (s.scope_id,s.root_id,s.revision_no,s.task_id)=(%s,%s,%s,%s)
                 AND (c.resource_id,c.version,c.kind)=(%s,%s,'external')""",
            (*key, turn.key[1], int(msg.resource_id), msg.version),
        ).fetchone()
        if not row:
            raise capabilities.CapabilityDenied()
        arguments, common = row
        return {k: v for k, v in arguments.items() if k not in (common or ()) or k in fields}, ()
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
    if not current_plan(turn) or not policy.permits(ref.tool):
        raise capabilities.CapabilityDenied()
    if not turn.db.execute(
        """SELECT available FROM preset_release
           WHERE (scope_id,resource_id,version)=(%s,%s,%s) AND available""",
        (scope.scope_id, int(turn.msg.resource_id), turn.msg.version),
    ).fetchone():
        raise capabilities.CapabilityDenied()
    return mcp.resolve(turn.db, scope, ref, read_only=policy.read_only and not binding(turn)[1])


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


def _arguments(turn, scope, cap):
    delegated = effective(turn.db, turn.msg).delegated
    args, files = _inputs(turn, cap.fields, delegated)
    source = "delegation_step" if delegated else "message"
    sources = {name: "attachment" if name == "files" else source for name in args}
    key = (scope.scope_id, int(turn.msg.root_id), turn.msg.revision_no, *turn.key[1:])
    answers = turn.db.execute(
        """SELECT question_id,answer FROM question
           WHERE (scope_id,root_id,revision_no,task_id,attempt_no)=(%s,%s,%s,%s,%s)
             AND recipient_id=%s AND answer IS NOT NULL ORDER BY question_id""",
        (*key, scope.principal_id),
    ).fetchall()
    for qid, text in answers:
        extra = json.loads(text)
        if not isinstance(extra, dict) or not extra or extra.keys() & (args.keys() | {"files", "operation_id"}):
            raise capabilities.CapabilityDenied()
        required = set(cap.parameters.get("required", ()))
        if extra.keys() - required:
            raise capabilities.CapabilityDenied()
        sources.update({k: f"question:{qid}" for k in extra})
        args.update(extra)
    return args, files, sources


def _ask(turn, scope, fields):
    turn.close("waiting")
    turn.db.execute(
        """INSERT INTO question(scope_id,root_id,revision_no,task_id,attempt_no,recipient_id,text,wait_version)
           VALUES(%s,%s,%s,%s,%s,%s,%s,1)""",
        (scope.scope_id, int(turn.msg.root_id), turn.msg.revision_no, *turn.key[1:],
         scope.principal_id, "请用 JSON 对象补充以下必填字段，当前尚未提交。 " + "、".join(fields)),
    )


def _intent(turn, scope, digest, sources):
    from psycopg.types.json import Jsonb

    oid, = turn.db.execute(
        "SELECT issue_mcp_intent(%s,%s,%s,%s)", (*turn.key[:2], digest, Jsonb(sources))
    ).fetchone()
    key, = turn.db.execute(
        "SELECT business_key FROM intent WHERE (scope_id,task_id,operation_id)=(%s,%s,%s)",
        (*turn.key[:2], oid),
    ).fetchone()
    turn.db.execute(
        """INSERT INTO step(scope_id,task_id,attempt_no,call_path,step_no,input_hash)
           VALUES(%s,%s,%s,'root',1,%s) ON CONFLICT DO NOTHING""",
        (*turn.key, digest),
    )
    return key


async def execute(turn, frozen):
    from app import operations as ledger

    ref = ConnectionRef.model_validate(frozen[0])
    simulated = frozen[1]
    request_id = uuid4()
    op = key = None
    sent = False
    try:
        with turn.authorized() as scope:
            cap = _check(turn, scope, ref)
        if "card" in cap.report:
            from app.connectors.a2a import worker

            return await worker.execute(turn, cap, simulated)
        with turn.authorized() as scope:
            args, files, sources = _arguments(turn, scope, cap)
            try:
                cap.prepare(args, operation_id=None if cap.read_only else "1", files=files)
            except capabilities.MissingFields as exc:
                _ask(turn, scope, exc.fields)
                return "waiting"
            request = json.dumps(args, sort_keys=True, allow_nan=False).encode()
            digest = sha256(request).digest()
            if not simulated and not cap.read_only:
                key = _intent(turn, scope, digest, sources)

        if key:
            record = ledger.prepare(turn.db, turn.holder, turn.ticket, key, 1)
            if record.observation != "prepared":
                return "tool_unknown"
            op = record.operation

        def authorize():
            nonlocal sent
            with turn.authorized() as active:
                if _check(turn, active, ref) != cap or _arguments(turn, active, cap) != (args, files, sources):
                    raise capabilities.CapabilityDenied()
                if not turn.db.execute(
                    """INSERT INTO mcp_invocation(scope_id,task_id,attempt_no,lease_epoch,request_id,request_hash)
                       VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    (*turn.key, turn.epoch, request_id, digest),
                ).rowcount:
                    raise capabilities.ResultUnknown()
                if op and ledger.mark_sending(turn.db, active, turn.msg, op, 1, request):
                    raise capabilities.ResultUnknown()
            sent = True

        if simulated:
            authorize()
            result = {"simulated": True, "validated_fields": sorted(args)}
        else:
            result = await mcp.invoke(
                turn.db, scope, ref, args, authorize=authorize, files=files,
                operation_id=str(op.operation_id) if op else None,
            )
        if op:
            state = result.get("state", "succeeded")
            if state not in ("succeeded", "failed", "accepted", "remote_cancelled"):
                raise capabilities.ResultUnknown()
            receipt = None if state == "accepted" else request_id
            if state == "accepted" and "query" in cap.actions:
                from app.jobs import adopt
                from app.storage import scoped

                try:
                    with scoped(turn.db, op.scope):
                        adopt.save(turn.db, op, cap, args, request_id, result)
                        ledger.observe_scoped(turn.db, op, ledger.Evidence(op, state))
                except ValueError:
                    raise capabilities.ResultUnknown() from None
            else:
                ledger.observe(turn.db, op, ledger.Evidence(op, state, receipt))
            if state in ("failed", "remote_cancelled"):
                return "tool_denied"
        with turn.authorized() as active:
            _check(turn, active, ref)
            _seal(turn, request_id, result)
        return "done"
    except capabilities.ResultUnknown:
        if op and sent:
            ledger.observe(turn.db, op, ledger.Evidence(op, "unknown"))
        return "tool_unknown"
    except capabilities.ToolFailed:
        if op and sent:
            ledger.observe(turn.db, op, ledger.Evidence(op, "failed", request_id))
        return "tool_denied"
    except (ValueError, capabilities.CapabilityDenied):
        return "tool_denied"
