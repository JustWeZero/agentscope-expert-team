"""One native expert task, with durable inference and read-only tool steps. No authority or model credentials in the guest."""

import asyncio
import logging
from contextlib import suppress
from time import monotonic

import psycopg
from agentscope.message import TextBlock
from botocore.exceptions import BotoCoreError, ClientError

from app.catalog.presets import load
from app.catalog.space_models import for_execution
from app.checkpoints import Blocked as CheckpointError
from app.checkpoints import Checkpoints, State, children
from app.context import prepare
from app.gateway import ModelRequest, Turn, failure, verified_state
from app.gateway.candidate import verified_turn
from app.models.gateway import assistant_message, prompt_size
from app.tools import Denied, authorize, check_prompt, native, uses_gateway
from app.waits import resume as wait_store
from contracts.models import Blocked, Prompt

from . import batch, final_guidance, job_finish
from .budget import Budget
from .recovery import UnknownOperation, restore, restore_files
from .tools import feedback, invoke, invoke_native, invoke_remote, seal
from .waits import park_before_tools


async def generate(
    pool, turn, gateway, checkpoint, prompt: Prompt, budget, previous, sealed=()
):
    wire = turn.ticket.model_dump(mode="json")
    interval = pool.hello["interval"]
    renew_at = monotonic() + interval

    def renew():
        nonlocal renew_at
        if monotonic() >= renew_at:
            pool.call("renew", ticket=wire)
            renew_at = monotonic() + interval

    def progress(frame):
        if not prompt.tools:
            turn.progress(frame)
        renew()

    def reasoning(part):
        turn.reasoning(part)
        renew()

    async def measure(candidate):
        from app.instances.guidance import authorize_final
        from app.tools.capabilities import with_preloaded_skills

        renew()
        with turn.authorized() as scope:
            expert, route = load(turn.db, scope, turn.msg, turn.broker)
            if not candidate.compact:
                expert = with_preloaded_skills(turn.db, scope, expert)
            if candidate.tools:
                check_prompt(turn.db, scope, expert, candidate, turn.msg)
            if candidate.final_draft is not None:
                authorize_final(turn.db, scope, turn.msg, expert)
        return await prompt_size(turn.broker, route, expert, candidate, turn.limit)

    async def summarize(chunk):
        if len(summaries) < len(sealed):
            saved = sealed[len(summaries)]
            if (
                saved.step != chunk.step_no
                or saved.number != chunk.request_no
                or saved.input_hash != chunk.input_hash()
            ):
                raise Blocked("ledger_conflict")
            summaries.append(saved.request_id)
            return checkpoint.summary(saved.request_id, saved.response_hash, saved.step)
        result = await request(chunk)
        if result.outcome != "completed":
            raise Blocked(
                result.outcome
                if failure(result.outcome) in ("model_unknown", "authorization_changed")
                else "summary_failed"
            )
        content = result.response.content
        if (
            len(content) != 1
            or not isinstance(content[0], TextBlock)
            or not content[0].text.strip()
        ):
            raise Blocked("summary_failed")
        text = content[0].text
        state = State(
            context={"request_id": str(result.request_id), "summary": text},
            results={},
            pending=[],
            watermark=int(turn.msg.event_id),
        )
        if previous:
            # The summary is a separate request. Preserve the still-pending
            # agent state and receipt until a continuation is itself sealed.
            state = previous.model_copy(
                update={
                    "context": {
                        **previous.context,
                        **state.context,
                        "pending_request_id": previous.context.get(
                            "pending_request_id", previous.context["request_id"]
                        ),
                    }
                }
            )
        budget.stamp(state)
        if not checkpoint.save(
            chunk.step_no,
            turn.files,
            state,
            chunk.call_path,
            request_id=result.request_id,
        ):
            raise Blocked("already_registered")
        summaries.append(result.request_id)
        renew()
        return text

    async def request(candidate):
        renew()
        created = checkpoint.begin(
            candidate.step_no,
            candidate.input_hash(),
            candidate.call_path,
            on_begin=budget.charge,
        )
        if not created and budget.reserved != candidate.step_no:
            raise Blocked("already_registered")
        budget.reserved = None
        return await _call(turn, gateway, candidate, progress, reasoning, renew)

    def refresh_guidance(candidate):
        from app.instances.guidance import queued

        with turn.authorized():
            return candidate.model_copy(update={"guides": queued(turn.db, turn.msg)})

    def remember_summary(candidate, cut):
        if cut:
            turn.compaction = (turn.roots[cut - 1], candidate.summary, summaries[-1])
            del turn.roots[:cut]

    summaries = []
    if prompt.retry_of is not None:
        return prompt, await request(prompt)
    track_guidance = turn.instance_id is not None and prompt.final_draft is None
    if track_guidance:
        prompt = refresh_guidance(prompt)
    prompt, cut = await prepare(
        prompt, turn.limit, measure, summarize, background=turn.compact_later
    )
    remember_summary(prompt, cut)
    if cut and track_guidance:
        refreshed = refresh_guidance(prompt)
        if refreshed.guides != prompt.guides:
            prompt, cut = await prepare(
                refreshed, turn.limit, measure, summarize, background=turn.compact_later
            )
            remember_summary(prompt, cut)
    if len(summaries) < len(sealed):
        raise Blocked("ledger_conflict")
    return prompt, await request(prompt)


async def _call(turn, gateway, prompt, progress, reasoning, renew):
    job = asyncio.create_task(
        gateway.call(
            turn.db,
            turn.holder,
            turn.ticket,
            prompt,
            (lambda _: renew()) if prompt.compact else progress,
            on_reasoning=reasoning,
        )
    )
    try:
        while not (await asyncio.wait([job], timeout=0.25))[0]:
            with turn.authorized() as scope:
                load(turn.db, scope, turn.msg, turn.broker)
            # A reasoning model can stay silent before its first visible delta.
            renew()
        return await job
    finally:
        if not job.done():
            job.cancel()
            with suppress(asyncio.CancelledError):
                await job


def _save_generation(
    turn, checkpoint, prompt, state, request_id, text, previous, binding
):
    through = None
    finishing = not state.pending and not turn.job_reviewed and "start_job" in turn.tools
    if finishing:
        with turn.authorized():
            finishing = job_finish.needs_review(turn)
        if finishing:
            state.context["job_final"] = True

    if turn.job_reviewed:
        state.context["job_reviewed"] = True
        state.context["job_partial"] = turn.job_partial

    def publish(scope):
        nonlocal through
        if prompt.tools:
            seal(turn, scope, state, prompt.step_no, request_id, previous, binding)
        if not state.pending:
            if finishing:
                turn.deferred = job_finish.park(turn, prompt.step_no, state)
                return
            for path in turn.job_delivery_paths:
                children.delivered(turn, path, prompt.step_no)
            through = final_guidance.defer(turn, prompt.step_no, request_id)
            if through is None:
                turn.publish(
                    scope,
                    answer=text,
                    request_id=request_id,
                    root_state="partial" if turn.job_partial else None,
                )

    saved = checkpoint.save(
        prompt.step_no,
        turn.files,
        state,
        prompt.call_path,
        request_id=request_id,
        on_publish=publish,
    )
    return saved, through, finishing


async def execute(
    pool, db, gateway, store, ticket, *, lookup=None, read_concurrency=1
):
    turn = Turn(db, pool.holder, ticket, gateway.broker)
    checkpoint = Checkpoints(db, pool.holder, ticket, store)
    wire = ticket.model_dump(mode="json")
    handle = None
    try:
        from app.connectors import expert as external

        with turn.authorized() as scope:
            binding = external.binding(turn)
            if not binding:
                gateway = for_execution(db, scope, turn.msg, gateway)
                turn.broker = gateway.broker
        if binding:
            return await external.execute(turn, binding)
        expert, prompt = turn.read()
        budget = Budget(turn)
        message = prompt.message
        store.client.head_bucket(Bucket=store.bucket)
        resume = restore(turn, checkpoint, expert, prompt, budget, lookup)
        if resume is None:
            return "done"
        prompt, saved, sealed = resume.prompt, resume.snapshot, resume.summaries
        if turn.epoch > 1:
            wait_store.claim(turn, saved)
        turn.job_reviewed = bool(saved and saved.state.context.get("job_reviewed"))
        turn.job_partial = bool(saved and saved.state.context.get("job_partial"))
        turn.job_delivery_paths = ()
        if saved and saved.state.context.get("job_final"):
            prompt = await job_finish.continuation(
                turn,
                checkpoint,
                prompt,
                saved.step,
                prompt.request_no - 1,
            )
            if prompt is None:
                return "job_incomplete"
        previous = saved.state if saved and saved.state.pending else None

        def open_sandbox(saved, previous):
            nonlocal handle
            handle, _ = pool.call("open", ticket=wire)
            if saved:
                restore_files(pool, handle, saved)
            request = pool.call(
                "infer",
                handle=handle,
                name=expert.name,
                instructions=expert.instructions,
                message=message,
                **({"tools": list(prompt.tools)} if prompt.tools else {}),
                **({"agent_state": previous.agent_state} if previous else {}),
            )
            if previous:
                ids = [p.id for p in previous.pending]
                identity = {"call_id": ids[0]} if len(ids) == 1 else {"call_ids": ids}
                return request == {"reply_id": previous.reply_id, **identity}
            return ModelRequest.model_validate(request).message == message

        if not open_sandbox(saved, previous):
            return "invalid_candidate"
        pool.call("renew", ticket=wire)
        while True:
            if previous:
                if not previous.receipts and park_before_tools(
                    turn, previous, prompt.step_no - 2
                ):
                    return "waiting"
                if not previous.receipts and len(previous.pending) > 1:
                    previous = await batch.invoke(
                        turn,
                        checkpoint,
                        budget,
                        prompt.step_no - 1,
                        previous,
                        read_concurrency,
                    )
                elif not previous.receipts:
                    binding = turn.tools[previous.pending[0].name]
                    args = (
                        turn,
                        checkpoint,
                        budget,
                        prompt.step_no - 1,
                        binding,
                        previous,
                    )
                    if uses_gateway(binding):
                        previous = await invoke_remote(*args)
                    elif isinstance(binding, native.Native):
                        previous = await invoke_native(*args, pool=pool, handle=handle)
                    else:
                        previous = invoke(*args)
                    if previous is None:
                        return "waiting"
                with turn.authorized() as scope:
                    for pending in previous.pending:
                        authorize(turn, scope, turn.tools[pending.name])
                exchanges = feedback(pool, handle, previous)
                pool.call("renew", ticket=wire)
                prompt = prompt.model_copy(update={"exchanges": exchanges})
            prompt, result = await generate(
                pool, turn, gateway, checkpoint, prompt, budget, previous, sealed
            )
            sealed = ()
            response = result.response
            if result.outcome != "completed" or not response or not response.is_last:
                if turn.instance_id is not None and result.outcome in (
                    "missing_finish",
                    "missing_terminal",
                ):
                    return "model_unknown"
                return failure(result.outcome)
            assistant = assistant_message(response.content)
            calls = assistant.get("tool_calls", [])
            text = assistant["content"] or ""
            binding = None
            if calls:
                if any(c["function"]["name"] not in turn.tools for c in calls):
                    return "tool_denied"
                binding = turn.tools[calls[0]["function"]["name"]]
            if (not calls and not text.strip()) or len(text) > 32000:
                return "invalid_candidate"
            candidate = pool.call(
                "complete",
                handle=handle,
                text=text,
                **({"tool_calls": calls} if prompt.tools else {}),
            )
            if prompt.tools:
                state = verified_turn(
                    candidate,
                    expert,
                    result.request_id,
                    message,
                    [*prompt.exchanges, assistant],
                    int(turn.msg.event_id),
                    {c["id"]: turn.tools[c["function"]["name"]].source for c in calls},
                    previous,
                )
            else:
                state = verified_state(
                    candidate,
                    expert,
                    result.request_id,
                    message,
                    text,
                    int(turn.msg.event_id),
                )
            if not state.pending and turn.compaction:
                through_root, summary, summary_request = turn.compaction
                state.context["final_compaction"] = [
                    through_root,
                    summary,
                    str(summary_request),
                ]
            budget.stamp(state)
            pool.call("renew", ticket=wire)
            if not state.pending:
                pool.call("release", handle=handle)
                handle = None

            committed, through, finishing = _save_generation(
                turn,
                checkpoint,
                prompt,
                state,
                result.request_id,
                text,
                previous,
                binding,
            )
            if not committed:
                return "model_unknown"
            if finishing:
                if turn.deferred:
                    return "waiting"
                prompt = await job_finish.continuation(
                    turn,
                    checkpoint,
                    prompt,
                    prompt.step_no,
                    prompt.request_no,
                )
                if prompt is None:
                    return "job_incomplete"
                previous = None
                if not open_sandbox(checkpoint.restore(), previous):
                    return "invalid_candidate"
                continue
            if not state.pending:
                turn.job_delivery_paths = ()
                if through is None:
                    if turn.stopped:
                        return "decision_stopped"
                    return "waiting" if turn.deferred else "done"
                with turn.authorized():
                    prompt = final_guidance.next_prompt(
                        turn, prompt, text, prompt.step_no, prompt.request_no, through
                    )
                previous = None
                handle, _ = pool.call("open", ticket=wire)
                request = pool.call(
                    "infer",
                    handle=handle,
                    name=expert.name,
                    instructions=expert.instructions,
                    message=message,
                )
                if ModelRequest.model_validate(request).message != message:
                    return "invalid_candidate"
                pool.call("renew", ticket=wire)
                continue
            pool.call("renew", ticket=wire)
            previous = state
            prompt = prompt.model_copy(
                update={
                    "step_no": prompt.step_no + 2,
                    "request_no": prompt.request_no + 1,
                    "purpose": "continuation",
                    "retry_of": None,
                    "guides": (),
                }
            )
    except UnknownOperation:
        return "tool_unknown"
    except Denied:
        return "tool_denied"
    except Blocked as exc:
        return failure(exc.code)
    except (CheckpointError, BotoCoreError, ClientError):
        return "storage_unavailable"
    except (ValueError, KeyError, TypeError):
        return "invalid_candidate"
    except psycopg.errors.CheckViolation:
        return "authorization_changed"
    except (PermissionError, RuntimeError, OSError):
        return "sandbox_unavailable"
    finally:
        if handle is not None:
            with suppress(PermissionError, OSError, RuntimeError):
                pool.call("release", handle=handle)


def run_once(pool, db, gateway, store, *, lookup=None, read_concurrency=1):
    ticket = pool.claim()
    if ticket is None:
        return None
    started = monotonic()
    outcome = asyncio.run(
        execute(
            pool,
            db,
            gateway,
            store,
            ticket,
            lookup=lookup,
            read_concurrency=read_concurrency,
        )
    )
    if outcome == "decision_stopped":
        # The decision and terminal failure were sealed in the same transaction.
        outcome = "budget_exhausted"
    elif outcome == "job_incomplete":
        outcome = "model_incomplete"
    elif outcome not in ("done", "waiting"):
        try:
            turn = Turn(db, pool.holder, ticket, gateway.broker)
            with turn.authorized() as scope:
                turn.publish(scope, reason=outcome)
        except PermissionError:
            outcome = "lost"
    if pool.proc.poll() is None:
        with suppress(OSError, RuntimeError):
            pool.call("detach", ticket=ticket.model_dump(mode="json"))
    return {
        "task": ticket.offer.message.task_id,
        "epoch": ticket.offer.lease_epoch,
        "outcome": outcome,
        "elapsed_ms": (monotonic() - started) * 1000,
    }


def serve(
    pool,
    db,
    gateway,
    store,
    stop,
    on_result,
    *,
    lookup=None,
    read_concurrency=1,
):
    """One trusted driver per slot. Retire a broken pool without replaying a turn."""
    next_collection = 0
    while not stop.is_set():
        result = run_once(
            pool,
            db,
            gateway,
            store,
            lookup=lookup,
            read_concurrency=read_concurrency,
        )
        if result:
            on_result(**result)
        else:
            if monotonic() >= next_collection:
                try:
                    store.sweep(db, scan_bucket=False)
                except (OSError, BotoCoreError, ClientError, psycopg.Error):
                    logging.getLogger(__name__).warning("Upload cleanup deferred")
                next_collection = monotonic() + 5
            stop.wait(0.12)
        if pool.proc.poll() is not None:
            raise RuntimeError("sandbox process stopped")
