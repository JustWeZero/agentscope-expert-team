"""Commit an ordered group of tool receipts as one authenticated execution step."""

from hashlib import sha256

from app import tools
from app.checkpoints import children
from app.gateway import mcp, variables
from app.gateway.candidate import last_assistant
from app.tools import discovery
from app.tools.batch import Invocation, execute
from app.tools.capabilities import Binding as Remote
from app.tools.capabilities import CapabilityDenied
from app.tools.results import disclose, persist
from .tools import DURABLE_NATIVE, durable_native


def verify_update(cursor):
    if cursor.rowcount != 1:
        raise ValueError("missing or conflicting tool ledger")


async def invoke(turn, checkpoint, budget, step, expected, limit):
    saved = checkpoint.restore()
    if (
        not saved
        or saved.step != step - 1
        or saved.state != expected
        or saved.state.receipts
    ):
        raise ValueError("pending checkpoint mismatch")
    state = saved.state
    turn.files = saved.files
    calls = last_assistant(state)["tool_calls"]
    bindings = [turn.tools[p.name] for p in state.pending]
    inputs = []
    for i, (p, call) in enumerate(zip(state.pending, calls, strict=True)):
        if p.source != bindings[i].source or p.id != call["id"]:
            raise tools.Denied
        inputs.append(tools.digest(p.source, call))
    digest = sha256(b"".join(inputs)).digest()

    created = checkpoint.begin(step, digest, on_begin=budget.charge)

    def authorize(item):
        pending = state.pending[item.ordinal]
        binding = bindings[item.ordinal]
        from app.tools import native

        with turn.authorized() as scope:
            tools.authorize(turn, scope, binding)
            if (
                not created
                and isinstance(binding, native.Native)
                and binding.name in DURABLE_NATIVE
            ):
                renewed = turn.db.execute(
                    """UPDATE tool_call SET writer_epoch=%s
                       WHERE (scope_id,task_id,attempt_no,reply_id,call_id,input_hash,ordinal)
                         =(%s,%s,%s,%s,%s,%s,%s)
                         AND started_at IS NOT NULL AND finished_at IS NULL""",
                    (
                        turn.epoch,
                        *turn.key,
                        state.reply_id,
                        item.id,
                        inputs[item.ordinal],
                        item.ordinal,
                    ),
                )
                if renewed.rowcount == 1:
                    return
            if (
                not created
                and tools.uses_gateway(binding)
                and mcp.sealed_dispatch(turn, pending.id, inputs[item.ordinal])
            ):
                verify_update(
                    turn.db.execute(
                        """UPDATE tool_call SET writer_epoch=%s
                       WHERE (scope_id,task_id,attempt_no,reply_id,call_id,input_hash,ordinal)
                         =(%s,%s,%s,%s,%s,%s,%s)
                         AND started_at IS NOT NULL AND finished_at IS NULL""",
                        (
                            turn.epoch,
                            *turn.key,
                            state.reply_id,
                            pending.id,
                            inputs[item.ordinal],
                            item.ordinal,
                        ),
                    )
                )
                return
            verify_update(
                turn.db.execute(
                    """UPDATE tool_call SET writer_epoch=%s,started_at=clock_timestamp()
                   WHERE (scope_id,task_id,attempt_no,reply_id,call_id,input_hash,ordinal,
                          step_no,request_id,source_id,source_version)
                      =(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) AND started_at IS NULL""",
                    (
                        turn.epoch,
                        *turn.key,
                        state.reply_id,
                        pending.id,
                        inputs[item.ordinal],
                        item.ordinal,
                        step - 1,
                        state.context["request_id"],
                        binding.id,
                        binding.version,
                    ),
                )
            )
            turn._record("tool.started", step=step, call_id=pending.id)

    completed = []
    deliveries = {}

    async def perform(item):
        from app.tools import native
        from app.tools.results import native_result

        binding = bindings[item.ordinal]
        outcome = None
        control = isinstance(binding, discovery.Binding)
        if tools.uses_gateway(binding):
            try:
                if control:
                    data = await discovery.invoke(
                        turn, binding, state.reply_id, item.call
                    )
                else:
                    data = await mcp.invoke(
                        turn, binding.ref, state.reply_id, item.call
                    )
            except (CapabilityDenied, variables.VariableDenied) as exc:
                raise tools.Denied from exc
            public = True
        else:
            with turn.authorized() as scope:
                tools.authorize(turn, scope, binding)
                query = tools.validate(binding, item.call)
                if isinstance(binding, native.Native):
                    if (
                        query is None
                        or binding.name == "remember"
                        or binding.name.startswith("file_")
                    ):
                        data = {
                            "error": "invalid_arguments",
                            "hint": "请单独调用该工具。",
                        }
                    elif binding.name in DURABLE_NATIVE:
                        data = None
                    else:
                        data = native.run(turn, scope, binding.name, query)
                else:
                    public = query and query.field in binding.tool.display_fields
                    data = (
                        tools.lookup(turn.db, scope.scope_id, binding, query)
                        if query
                        else {"error": "invalid_arguments"}
                    )
            if isinstance(binding, native.Native):
                if data is None:
                    data = await durable_native(
                        turn, checkpoint, step, binding, state, item.id, query
                    )
                    if binding.name == "read_job_child":
                        deliveries[item.ordinal] = query.child_id
                outcome = native_result(binding.name, data)
        if outcome is None:
            outcome = disclose(data, public=public, control=control)
        with turn.authorized() as scope:
            tools.authorize(turn, scope, binding)
            turn._record("tool.delta", step=step, call_id=item.id)
        completed.append(item.ordinal)
        return outcome

    items = [
        Invocation(i, call, isinstance(bindings[i], Remote))
        for i, call in enumerate(calls)
    ]
    outcomes = await execute(items, invoke=perform, authorize=authorize, limit=limit)
    state.receipts = {
        p.id: outcome.model for p, outcome in zip(state.pending, outcomes, strict=True)
    }
    budget.stamp(state)

    def finish(scope):
        for i in completed:
            pending = state.pending[i]
            tools.authorize(turn, scope, bindings[i])
            verify_update(
                turn.db.execute(
                    """UPDATE tool_call SET writer_epoch=%s,finished_at=clock_timestamp(),result_hash=%s
                   WHERE (scope_id,task_id,attempt_no,reply_id,call_id,input_hash,ordinal)
                    =(%s,%s,%s,%s,%s,%s,%s) AND finished_at IS NULL AND wait_version IS NULL""",
                    (
                        turn.epoch,
                        sha256(outcomes[i].model.encode()).digest(),
                        *turn.key,
                        state.reply_id,
                        pending.id,
                        inputs[i],
                        i,
                    ),
                )
            )
            if (
                not isinstance(bindings[i], discovery.Binding)
                or outcomes[i].detail is not None
            ):
                persist(turn, pending, outcomes[i])
            if i in deliveries:
                children.delivered(turn, deliveries[i], step)
            turn._record("tool.finished", step=step, call_id=pending.id)

    if not checkpoint.save(step, saved.files, state, on_publish=finish):
        raise ValueError("duplicate result")
    restored = checkpoint.restore()
    if not restored or restored.step != step or restored.state != state:
        raise ValueError("receipt checkpoint mismatch")
    return restored.state
