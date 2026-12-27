"""One synchronous tool per generation. The next inference consumes its receipt."""

from hashlib import sha256

import psycopg

from app import tools
from app.checkpoints.payload import encode
from app.gateway.candidate import last_assistant, verify_feedback


def require_one(cursor):
    if cursor.rowcount != 1:
        raise ValueError("missing or conflicting tool ledger")


def seal(turn, scope, state, step, request_id, previous, binding):
    if previous:
        (prior,) = previous.pending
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
    if state.pending:
        (p,) = state.pending
        message = last_assistant(state)
        call = message["tool_calls"][0]
        require_one(
            turn.db.execute(
                """INSERT INTO tool_call(scope_id,task_id,attempt_no,call_path,step_no,request_id,reply_id,
                   call_id,source_id,source_version,input_hash,writer_epoch)
               VALUES(%s,%s,%s,'root',%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (
                    *turn.key,
                    step,
                    request_id,
                    state.reply_id,
                    p.id,
                    binding.id,
                    binding.version,
                    tools.digest(p.source, call),
                    turn.epoch,
                ),
            )
        )
        if message["content"] and message["content"].strip():
            turn._record(
                "expert.intermediate", message["content"], step=step, call_id=p.id
            )


def invoke(turn, checkpoint, budget, step, binding, expected):
    """Never dispatch from an uncommitted candidate or deliver a volatile result."""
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
    predicate = """scope_id=%s AND task_id=%s AND attempt_no=%s AND reply_id=%s AND call_id=%s AND input_hash=%s"""

    def start(scope):
        tools.authorize(turn, scope, binding)
        tools.validate(binding, call)
        budget.charge(scope)
        budget.check()
        require_one(
            turn.db.execute(
                f"""UPDATE tool_call SET writer_epoch=%s,started_at=clock_timestamp() WHERE {predicate}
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
        raise ValueError("already dispatched")
    try:
        # The read itself shares the short authorization transaction: no
        # network I/O or guest execution under locks.
        with turn.authorized() as scope:
            tools.authorize(turn, scope, binding)
            query = tools.validate(binding, call)
            budget.check()
            data = (
                tools.lookup(turn.db, scope.scope_id, binding, query)
                if query
                else {
                    "error": "invalid_arguments",
                    "hint": "Use the declared object_id and field strings.",
                }
            )
            turn._record("tool.delta", step=step, call_id=pending.id)
    except (TimeoutError, OSError, psycopg.OperationalError):
        with turn.authorized():
            require_one(
                turn.db.execute(
                    f"UPDATE tool_call SET writer_epoch=%s,wait_version=1 WHERE {predicate} AND finished_at IS NULL",
                    (turn.epoch, *ident),
                )
            )
            turn._record("task.waiting", step=step, call_id=pending.id)
            turn.close("waiting")
        return None

    output = encode(data).decode()
    state.receipts = {pending.id: output}
    budget.stamp(state)
    result_hash = sha256(output.encode()).digest()

    def finish(scope):
        tools.authorize(turn, scope, binding)
        require_one(
            turn.db.execute(
                f"""UPDATE tool_call SET writer_epoch=%s,finished_at=clock_timestamp(),result_hash=%s
                WHERE {predicate} AND finished_at IS NULL AND wait_version IS NULL""",
                (turn.epoch, result_hash, *ident),
            )
        )
        # Publish only a typed preview from the trusted adapter in the
        # receipt transaction. Do not echo an arbitrary model argument or JSON.
        field = (
            query.field
            if query and query.field in binding.tool.display_fields
            else None
        )
        if field or data.get("error") == "invalid_arguments":
            turn.db.execute(
                """INSERT INTO tool_display(scope_id,task_id,call_id,field_name,display_value,error)
                   VALUES(%s,%s,%s,%s,%s,%s)""",
                (
                    *turn.key[:2],
                    pending.id,
                    field,
                    data.get("value") if field else None,
                    data.get("error"),
                ),
            )
        turn._record("tool.finished", step=step, call_id=pending.id)

    if not checkpoint.save(step, saved.files, state, on_publish=finish):
        raise ValueError("duplicate result")
    result = checkpoint.restore()
    if not result or result.step != step or result.state != state:
        raise ValueError("receipt checkpoint mismatch")
    with turn.authorized() as scope:
        tools.authorize(turn, scope, binding)
        if not turn.db.execute(
            f"SELECT 1 FROM tool_call WHERE {predicate} AND result_hash=%s AND consumed_by IS NULL",
            (*ident, result_hash),
        ).fetchone():
            raise ValueError("unverified receipt")
    return result.state


def feedback(pool, handle, state):
    (pending,) = state.pending
    item = {
        "role": "tool",
        "tool_call_id": pending.id,
        "content": state.receipts[pending.id],
    }
    transcript = [*state.context["transcript"], item]
    reply = pool.call(
        "feedback", handle=handle, reply_id=state.reply_id, results=[item]
    )
    verify_feedback(reply, state, transcript)
    return tuple(transcript)
