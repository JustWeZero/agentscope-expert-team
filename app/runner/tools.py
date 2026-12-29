"""Record pending calls and consume each exact receipt at the next inference."""

from dataclasses import dataclass
from hashlib import sha256

import psycopg

from app import tools
from app.checkpoints import children
from app.checkpoints.payload import Pending, Snapshot, State
from app.gateway import mcp, variables
from app.gateway.candidate import last_assistant, verify_feedback
from app.tools import capabilities, discovery, native
from app.tools.results import disclose, native_result, persist


def require_one(cursor):
    if cursor.rowcount != 1:
        raise ValueError("missing or conflicting tool ledger")


def seal(turn, scope, state, step, request_id, previous, binding):
    if previous:
        for prior in previous.pending:
            _consume(turn, scope, previous, request_id, prior)
    if state.pending:
        message = last_assistant(state)
        for ordinal, (p, call) in enumerate(
            zip(state.pending, message["tool_calls"], strict=True)
        ):
            source = binding if len(state.pending) == 1 else turn.tools[p.name]
            if source.source != p.source:
                raise tools.Denied
            require_one(
                turn.db.execute(
                    """INSERT INTO tool_call(scope_id,task_id,attempt_no,call_path,step_no,request_id,reply_id,
                   call_id,ordinal,source_id,source_version,input_hash,writer_epoch)
               VALUES(%s,%s,%s,'root',%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    (
                        *turn.key,
                        step,
                        request_id,
                        state.reply_id,
                        p.id,
                        ordinal,
                        source.id,
                        source.version,
                        tools.digest(p.source, call),
                        turn.epoch,
                    ),
                )
            )
        if message["content"] and message["content"].strip():
            turn._record(
                "expert.intermediate",
                message["content"],
                step=step,
                call_id=state.pending[0].id,
            )


def _consume(turn, scope, previous, request_id, prior):
    tools.authorize(turn, scope, turn.tools[prior.name])
    require_one(
        turn.db.execute(
            """UPDATE tool_call SET writer_epoch=%s,consumed_by=%s WHERE scope_id=%s AND task_id=%s AND attempt_no=%s
                AND reply_id=%s AND call_id=%s AND result_hash=%s AND consumed_by IS NULL""",
            (
                turn.epoch,
                request_id,
                *turn.key,
                previous.reply_id,
                prior.id,
                sha256(previous.receipts[prior.id].encode()).digest(),
            ),
        )
    )


@dataclass(frozen=True)
class Prepared:
    snapshot: Snapshot
    state: State
    pending: Pending
    call: dict
    ident: tuple[int, int, int, str, str, bytes]


PREDICATE = """scope_id=%s AND task_id=%s AND attempt_no=%s AND reply_id=%s AND call_id=%s AND input_hash=%s"""


def _prepare(turn, checkpoint, budget, step, binding, expected):
    saved = checkpoint.restore()
    if not saved or saved.step != step - 1 or saved.state != expected:
        raise ValueError("pending checkpoint mismatch")
    state = saved.state
    turn.files = saved.files
    (pending,) = state.pending
    (call,) = last_assistant(state)["tool_calls"]
    if pending.source != binding.source or state.receipts:
        raise ValueError("wrong source or duplicate delivery")
    digest = tools.digest(pending.source, call)
    ident = (*turn.key, state.reply_id, pending.id, digest)

    def start(scope):
        tools.authorize(turn, scope, binding)
        tools.validate(binding, call)
        budget.charge(scope)
        require_one(
            turn.db.execute(
                f"""UPDATE tool_call SET writer_epoch=%s,started_at=clock_timestamp() WHERE {PREDICATE}
                 AND started_at IS NULL AND step_no=%s AND request_id=%s
                 AND source_id=%s AND source_version=%s""",
                (
                    turn.epoch,
                    *ident,
                    step - 1,
                    state.context["request_id"],
                    binding.id,
                    binding.version,
                ),
            )
        )
        turn._record("tool.started", step=step, call_id=pending.id)

    if not checkpoint.begin(step, digest, on_begin=start):
        with turn.authorized() as scope:
            tools.authorize(turn, scope, binding)
            sealed_remote = tools.uses_gateway(binding) and mcp.sealed_dispatch(
                turn, pending.id, digest
            )
            sealed_effect = isinstance(binding, native.Native) and native.sealed_effect(
                turn, binding.name, pending.id
            )
            if not (sealed_remote or sealed_effect):
                raise ValueError("missing sealed tool receipt")
            require_one(
                turn.db.execute(
                    f"""UPDATE tool_call SET writer_epoch=%s WHERE {PREDICATE}
                    AND started_at IS NOT NULL AND finished_at IS NULL""",
                    (turn.epoch, *ident),
                )
            )
    return Prepared(saved, state, pending, call, ident)


def invoke(turn, checkpoint, budget, step, binding, expected):
    """Never dispatch from an uncommitted candidate or deliver a volatile result."""
    prepared = _prepare(turn, checkpoint, budget, step, binding, expected)
    try:
        # The read itself shares the short authorization transaction: no
        # network I/O or guest execution under locks.
        with turn.authorized() as scope:
            tools.authorize(turn, scope, binding)
            query = tools.validate(binding, prepared.call)
            data = (
                tools.lookup(turn.db, scope.scope_id, binding, query)
                if query
                else {
                    "error": "invalid_arguments",
                    "hint": "Use the declared object_id and field strings.",
                }
            )
            turn._record("tool.delta", step=step, call_id=prepared.pending.id)
    except (TimeoutError, OSError, psycopg.OperationalError):
        with turn.authorized():
            require_one(
                turn.db.execute(
                    f"UPDATE tool_call SET writer_epoch=%s,wait_version=1 WHERE {PREDICATE} AND finished_at IS NULL",
                    (turn.epoch, *prepared.ident),
                )
            )
            turn._record("task.waiting", step=step, call_id=prepared.pending.id)
            turn.close("waiting")
        return None
    return _publish(turn, checkpoint, budget, step, binding, prepared, data, query)


DURABLE_NATIVE = frozenset(
    (
        "ask_user",
        "start_job",
        "read_job",
        "start_job_child",
        "read_job_child",
        "yield_execution",
    )
)


async def durable_native(turn, checkpoint, step, binding, state, call_id, query):
    from app.jobs import native as jobs
    from app.runner import subcalls

    if query is None:
        return {"error": "invalid_arguments"}
    if binding.name == "ask_user":
        with turn.authorized() as scope:
            answer = native.question_answer(turn, scope, call_id)
        if answer is None:
            raise tools.Denied
        return answer
    if binding.name == "start_job":
        return await jobs.start(
            turn,
            query.arguments,
            reply_id=state.reply_id,
            call_id=call_id,
            call_path="root",
            step_no=step,
        )
    if binding.name == "read_job":
        return await jobs.read(turn, query.job_id, cursor=query.cursor)
    if binding.name == "start_job_child":
        return await subcalls.start(
            turn, checkpoint, state.reply_id, call_id, query.arguments
        )
    if binding.name == "read_job_child":
        return await subcalls.read(turn, checkpoint, query)
    return {"state": "resumed"}


async def invoke_native(
    turn, checkpoint, budget, step, binding, expected, *, pool, handle
):
    from app.tools import work_files

    prepared = _prepare(turn, checkpoint, budget, step, binding, expected)
    pending = prepared.pending
    with turn.authorized() as scope:
        tools.authorize(turn, scope, binding)
        query = tools.validate(binding, prepared.call)
        if query is None:
            data = {"error": "invalid_arguments"}
        elif binding.name not in DURABLE_NATIVE and not binding.name.startswith(
            "file_"
        ):
            data = native.run(turn, scope, binding.name, query, call_id=pending.id)
    if query is not None:
        if binding.name in DURABLE_NATIVE:
            data = await durable_native(
                turn, checkpoint, step, binding, prepared.state, pending.id, query
            )
        elif binding.name.startswith("file_"):
            data = work_files.dispatch(
                turn, scope, prepared.snapshot, pool, handle, binding.name, query
            )
    return _publish(
        turn,
        checkpoint,
        budget,
        step,
        binding,
        prepared,
        data,
        child_path=query.child_id
        if query is not None and binding.name == "read_job_child"
        else None,
    )


async def invoke_remote(turn, checkpoint, budget, step, binding, expected):
    prepared = _prepare(turn, checkpoint, budget, step, binding, expected)
    try:
        if isinstance(binding, discovery.Binding):
            result = await discovery.invoke(
                turn, binding, prepared.state.reply_id, prepared.call
            )
        else:
            result = await mcp.invoke(
                turn, binding.ref, prepared.state.reply_id, prepared.call
            )
    except (capabilities.CapabilityDenied, variables.VariableDenied) as exc:
        raise tools.Denied from exc
    return _publish(turn, checkpoint, budget, step, binding, prepared, result)


def _publish(
    turn,
    checkpoint,
    budget,
    step,
    binding,
    prepared,
    data,
    query=None,
    *,
    child_path=None,
):
    state, pending, ident = (
        prepared.state,
        prepared.pending,
        prepared.ident,
    )
    remote = tools.uses_gateway(binding) or isinstance(binding, native.Native)
    control = isinstance(binding, discovery.Binding)
    field = (
        query.field if query and query.field in binding.tool.display_fields else None
    )
    outcome = (
        native_result(binding.name, data)
        if isinstance(binding, native.Native)
        else disclose(data, public=remote or field is not None, control=control)
    )
    output = outcome.model
    state.receipts = {pending.id: output}
    budget.stamp(state)
    result_hash = sha256(output.encode()).digest()

    def finish(scope):
        tools.authorize(turn, scope, binding)
        if tools.uses_gateway(binding):
            turn._record("tool.delta", step=step, call_id=pending.id)
        require_one(
            turn.db.execute(
                f"""UPDATE tool_call SET writer_epoch=%s,finished_at=clock_timestamp(),result_hash=%s
                WHERE {PREDICATE} AND finished_at IS NULL AND wait_version IS NULL""",
                (turn.epoch, result_hash, *ident),
            )
        )
        if child_path is not None:
            children.delivered(turn, child_path, step)
        # Publish only a typed preview from the trusted adapter in the
        # receipt transaction. Do not echo an arbitrary model argument or JSON.
        if (not control or outcome.detail is not None) and (
            field or remote or outcome.error
        ):
            persist(turn, pending, outcome)
        if not remote and (field or data.get("error") == "invalid_arguments"):
            turn.db.execute(
                """INSERT INTO tool_display(scope_id,task_id,call_id,field_name,display_value,error)
                   VALUES(%s,%s,%s,%s,%s,%s)""",
                (
                    *turn.key[:2],
                    pending.id,
                    field,
                    outcome.detail if field and not outcome.error else None,
                    outcome.error,
                ),
            )
        turn._record("tool.finished", step=step, call_id=pending.id)

    if not checkpoint.save(step, turn.files, state, on_publish=finish):
        raise ValueError("duplicate result")
    result = checkpoint.restore()
    if not result or result.step != step or result.state != state:
        raise ValueError("receipt checkpoint mismatch")
    with turn.authorized() as scope:
        tools.authorize(turn, scope, binding)
        if not turn.db.execute(
            f"SELECT 1 FROM tool_call WHERE {PREDICATE} AND result_hash=%s AND consumed_by IS NULL",
            (*ident, result_hash),
        ).fetchone():
            raise ValueError("unverified receipt")
    return result.state


def feedback(pool, handle, state):
    items = [
        {
            "role": "tool",
            "tool_call_id": pending.id,
            "content": state.receipts[pending.id],
        }
        for pending in state.pending
    ]
    transcript = [*state.context["transcript"], *items]
    reply = pool.call("feedback", handle=handle, reply_id=state.reply_id, results=items)
    verify_feedback(reply, state, transcript)
    return tuple(transcript)
