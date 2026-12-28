"""One external operation, one durable message per directed answer."""

import asyncio
import json
from hashlib import sha256
from uuid import uuid4

from app import operations as ledger
from app.connectors import capabilities, catalog, expert
from app.conversations import files
from app.gateway.policy import effective
from app.identity import Rejected

from . import outbound
from .catalog import token


def previous(turn, oid, scope):
    return turn.db.execute(
        """SELECT e.ordinal,e.remote_task,e.remote_context,e.remote_question,q.answer,e.attempt_no
             FROM a2a_exchange e LEFT JOIN question q
               ON q.question_id=e.question_id AND (q.scope_id,q.root_id,q.revision_no,q.task_id,
                  q.attempt_no,q.recipient_id)=(%s,%s,%s,%s,%s,%s)
            WHERE e.operation_id=%s ORDER BY ordinal DESC LIMIT 1""",
        (turn.key[0], int(turn.msg.root_id), turn.msg.revision_no, *turn.key[1:],
         scope.principal_id, oid),
    ).fetchone()


def context(turn, delegated):
    row = turn.db.execute(
        """SELECT e.remote_context FROM mcp_trace h
           JOIN operation o USING(operation_id,scope_id,task_id)
           JOIN a2a_exchange e USING(operation_id)
           JOIN root_task r ON (r.scope_id,r.conversation_id)=(h.scope_id,h.conversation_id)
           WHERE (r.scope_id,r.root_id,r.revision_no)=(%s,%s,%s)
             AND (h.resource_id,h.version)=(%s,%s)
             AND ((%s AND (h.root_id,h.revision_no)=(r.root_id,r.revision_no))
               OR (NOT %s AND h.root_id<r.root_id AND EXISTS (
                   SELECT FROM root_task prior WHERE (prior.scope_id,prior.root_id,prior.revision_no)=
                     (h.scope_id,h.root_id,h.revision_no) AND prior.state='done'
                     AND prior.instance_id IS NOT DISTINCT FROM r.instance_id)))
             AND o.observation='succeeded' AND o.tracking='active'
             AND h.task_id<>%s AND e.remote_context IS NOT NULL
           ORDER BY o.observed_at DESC,e.ordinal DESC LIMIT 1""",
        (turn.key[0], int(turn.msg.root_id), turn.msg.revision_no, int(turn.msg.resource_id),
         turn.msg.version, delegated, delegated, turn.key[1]),
    ).fetchone()
    return row[0] if row else None


def selected_file(turn, name):
    rows = turn.db.execute(
        """SELECT f.file_id,f.version,f.name,f.mime,f.object_key,f.digest,f.size_bytes
           FROM delegated_tools d JOIN supervisor_plan p
             ON (p.scope_id,p.task_id)=(d.scope_id,d.source_id)
           JOIN task t ON (t.scope_id,t.task_id)=(p.scope_id,p.task_id)
           JOIN input_draft i ON (i.scope_id,i.root_id,i.revision_no,i.resource_id,i.version)
             =(t.scope_id,t.root_id,t.revision_no,t.resource_id,t.version)
           JOIN input_file f ON (f.scope_id,f.draft_id)=(i.scope_id,i.draft_id)
           WHERE (d.scope_id,d.target_id)=(%s,%s) AND f.ordinal IS NOT NULL AND f.name=%s
             AND EXISTS (SELECT FROM jsonb_array_elements(p.definition->'team'->'steps') s
                         WHERE s->>'key'=d.step_key AND s->'input_fields' ? 'files')""",
        (*turn.key[:2], name),
    ).fetchall()
    if len(rows) != 1 or rows[0][-1] > 1048576:
        raise capabilities.CapabilityDenied()
    return rows[0]


def parameters(turn, cap, delegated):
    args, refs = expert._inputs(turn, cap.fields, delegated)
    if delegated and "task" in cap.fields and "task" not in args:
        args["task"], = turn.db.execute(
            "SELECT instruction FROM delegated_tools WHERE (scope_id,target_id)=(%s,%s)",
            turn.key[:2],
        ).fetchone()
    if not args or args.keys() - set(cap.fields):
        raise capabilities.CapabilityDenied()
    if delegated and isinstance(args.get("files"), str):
        fid, version, *file = selected_file(turn, args["files"])
        args["files"] = [{"file_id": str(fid), "version": version}]
        return args, [tuple(file)]
    if "files" in args and not refs:
        raise capabilities.CapabilityDenied()
    rows = files.references(turn.db, turn.msg) if refs else []
    if len(rows) != len(refs) or any(r[4] > 1048576 for r in rows):
        raise capabilities.CapabilityDenied()
    return args, rows


def output(turn, op, result, skill, secret):
    try:
        data = json.loads(result.text)
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        data = {"text": result.text}
    data.pop("attachments", None)
    metadata = []
    for index, file in enumerate(result.attachments, 1):
        file.validate(skill["output_modes"], secret)
        turn.db.execute(
            "INSERT INTO a2a_artifact VALUES(%s,%s,%s,%s,%s)",
            (op.operation_id, index, file.name, file.media_type, file.content),
        )
        metadata.append(dict(name=file.name, media_type=file.media_type, version=1,
                             ordinal=index, sha256=sha256(file.content).hexdigest()))
    if metadata:
        data["attachments"] = metadata
    data["operation_id"] = str(op.operation_id)
    if (not result.text.strip() and not metadata) or len(json.dumps(data).encode()) > 65536:
        raise capabilities.ResultUnknown()
    return data


def ask(turn, scope, op, ordinal, result):
    if not result.task_id or not result.question_id or len(result.text) > 31000:
        raise capabilities.ResultUnknown()
    turn.close("waiting")
    qid, = turn.db.execute(
        """INSERT INTO question(scope_id,root_id,revision_no,task_id,attempt_no,recipient_id,text,wait_version)
           VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING question_id""",
        (scope.scope_id, int(turn.msg.root_id), turn.msg.revision_no, *turn.key[1:],
         scope.principal_id, "外部 Agent 追问，答复将发给原服务。请勿填写凭据。\n" + result.text, ordinal),
    ).fetchone()
    turn.db.execute(
        """UPDATE a2a_exchange SET question_id=%s,remote_question=%s
           WHERE (operation_id,ordinal)=(%s,%s)""",
        (qid, result.question_id, op.operation_id, ordinal),
    )


async def execute(turn, cap, simulated):
    ref = cap.ref
    card = cap.report["card"]
    skill = cap.report["tools"][cap.tool]["skill"]
    sent = False
    message = uuid4()
    with turn.authorized() as scope:
        delegated = effective(turn.db, turn.msg).delegated
        args, rows = parameters(turn, cap, delegated)
        sources = {k: "attachment" if k == "files" else "delegation_step" if delegated else "message" for k in args}
        raw = json.dumps(args, sort_keys=True, allow_nan=False).encode()
        digest = sha256(raw).digest()
        if simulated:
            seal(turn, message, digest, {"simulated": True, "validated_fields": sorted(args)})
            return "done"
        draft, _ = catalog.resolve(turn.db, scope, ref)
        secret = token(turn.db, scope, draft, ref.origin == "shared")
        key = expert._intent(turn, scope, digest, sources)

    record = ledger.prepare(turn.db, turn.holder, turn.ticket, key, 1)
    op = record.operation
    oid = op.operation_id

    def check(active):
        if expert._check(turn, active, ref) != cap or parameters(turn, cap, delegated) != (args, rows):
            raise capabilities.CapabilityDenied()
        current = ledger._locked(turn.db, op)
        if current.tracking != "active" or current.receipt_ref or turn.db.execute(
            "SELECT 1 FROM mcp_trace WHERE operation_id=%s AND stop_marked_at IS NOT NULL", (oid,)
        ).fetchone():
            raise capabilities.CapabilityDenied()

    with turn.authorized() as active:
        check(active)
        last = previous(turn, oid, scope)
        ordinal = last[0] + 1 if last else 1
        answer = last[4] if last else None
        remote = last[1] if last else None
        ctx = last[2] if last else context(turn, delegated) if draft["continue_context"] else None
        if last and (last[5] != turn.key[2] or not remote or (last[3] and not answer)):
            return "tool_unknown"
        if not last and record.observation != "prepared":
            return "tool_unknown"

    def authorize():
        nonlocal sent
        with turn.authorized() as active:
            check(active)
            if previous(turn, oid, scope) != last:
                raise capabilities.ResultUnknown()
            if not last and ledger.mark_sending(turn.db, active, turn.msg, op, 1, raw):
                raise capabilities.ResultUnknown()
            turn.db.execute(
                """INSERT INTO a2a_exchange(operation_id,ordinal,message_id,attempt_no,remote_task,remote_context)
                   VALUES(%s,%s,%s,%s,%s,%s)""",
                (oid, ordinal, message, turn.key[2], remote, ctx),
            )
        sent = True

    async def update(result):
        nonlocal remote, ctx
        if not result.task_id and not result.context_id:
            return
        with turn.authorized() as active:
            check(active)
            turn.db.execute(
                """UPDATE a2a_exchange SET remote_task=%s,remote_context=%s
                   WHERE (operation_id,ordinal)=(%s,%s) AND question_id IS NULL""",
                (result.task_id, result.context_id, oid, ordinal),
            )
        remote, ctx = result.task_id, result.context_id
        if result.task_id:
            ledger.observe(turn.db, op, ledger.Evidence(op, "accepted"))

    async def exchange():
        nonlocal ordinal
        if await outbound.discover(card["card_url"], binding=card["binding"], timeout=cap.timeout) != card:
            raise capabilities.CapabilityDenied()
        result = None
        if not last or answer:
            text = answer or json.dumps({k: v for k, v in args.items() if k != "files"}, ensure_ascii=False)
            attachments = tuple(outbound.Attachment(name, mime, files.store().get(key, digest.hex(), size))
                                for name, mime, key, digest, size in ([] if answer else rows))
            try:
                result = await outbound.send(
                    card, secret, skill=skill, text=text, message_id=str(message), task_id=remote,
                    context_id=ctx, question_id=last[3] if last else None, attachments=attachments,
                    stream=draft["stream"], authorize=authorize, on_update=update, timeout=cap.timeout,
                )
            except outbound.WireError as exc:
                if not sent or not remote or exc.code not in ("a2a_incomplete", "a2a_unavailable", "a2a_timeout"):
                    raise
        else:
            ordinal = last[0]
        subscribe = draft["stream"]
        while result is None or result.state in ("submitted", "working"):
            if not remote or not ctx:
                raise capabilities.ResultUnknown()
            with turn.authorized() as active:
                check(active)
            method = outbound.subscribe if subscribe else outbound.get_task
            try:
                result = await method(card, secret, task_id=remote, context_id=ctx, timeout=cap.timeout)
            except outbound.WireError as exc:
                if not subscribe or exc.code not in ("a2a_incomplete", "a2a_unavailable"):
                    raise
            subscribe = False
            if not result or result.state in ("submitted", "working"):
                await asyncio.sleep(0.25)
        return result

    try:
        async with asyncio.timeout(cap.timeout):
            result = await exchange()
        if result.state in ("canceled", "failed", "rejected"):
            state = "remote_cancelled" if result.state == "canceled" else "failed"
            ledger.observe(turn.db, op, ledger.Evidence(op, state, message))
            return "tool_denied"
        with turn.authorized() as active:
            check(active)
            if result.state == "input_required":
                ask(turn, active, op, ordinal, result)
                return "waiting"
            if result.state != "completed":
                raise capabilities.ResultUnknown()
            data = output(turn, op, result, card["skills"][skill], secret)
            ledger.observe_scoped(turn.db, op, ledger.Evidence(op, "succeeded", message))
            seal(turn, message, digest, data)
        return "done"
    except (outbound.WireError, TimeoutError, capabilities.ResultUnknown, capabilities.CapabilityDenied, Rejected):
        if sent or last:
            ledger.observe(turn.db, op, ledger.Evidence(op, "unknown"))
            return "tool_unknown"
        return "tool_denied"


def seal(turn, message, digest, data):
    turn.db.execute(
        """INSERT INTO mcp_invocation(scope_id,task_id,attempt_no,lease_epoch,request_id,request_hash)
           VALUES (%s,%s,%s,%s,%s,%s)""", (*turn.key, turn.epoch, message, digest),
    )
    expert._seal(turn, message, data)
