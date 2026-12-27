"""One native, tool-free turn. No authority or model credentials in the guest."""

import asyncio
from contextlib import suppress
from time import monotonic

import psycopg
from agentscope.message import TextBlock
from botocore.exceptions import BotoCoreError, ClientError

from app.catalog.presets import load
from app.checkpoints import Blocked as CheckpointError
from app.checkpoints import Checkpoints
from app.context import prepare
from app.gateway import ModelRequest, Turn, failure, verified_state
from app.models.gateway import prompt_size
from contracts.models import Blocked, Prompt


async def generate(pool, turn, gateway, prompt: Prompt):
    wire = turn.ticket.model_dump(mode="json")
    interval = pool.hello["interval"]
    renew_at = monotonic() + interval

    def renew():
        nonlocal renew_at
        if monotonic() >= renew_at:
            pool.call("renew", ticket=wire)
            renew_at = monotonic() + interval

    def progress(frame):
        turn.progress(frame)
        renew()

    def reasoning(part):
        turn.reasoning(part)
        renew()

    async def measure(candidate):
        renew()
        with turn.authorized() as scope:
            expert, route = load(turn.db, scope, turn.msg, turn.broker)
        return await prompt_size(turn.broker, route, expert, candidate, turn.limit)

    async def summarize(chunk):
        if chunk.step_no == 2:
            turn.context_event("context.compacting")
        result = await generate(pool, turn, gateway, chunk)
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
        return content[0].text

    if not prompt.compact:
        prompt, cut = await prepare(prompt, turn.limit, measure, summarize)
        if cut:
            turn.compaction = (turn.roots[cut - 1], prompt.summary)
            turn.context_event("context.compacted")
            pool.call("renew", ticket=wire)
            renew_at = monotonic() + interval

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


async def execute(pool, db, gateway, store, ticket):
    turn = Turn(db, pool.holder, ticket, gateway.broker)
    checkpoint = Checkpoints(db, pool.holder, ticket, store)
    wire = ticket.model_dump(mode="json")
    handle = None
    try:
        expert, prompt, digest = turn.read()
        message = prompt.message
        store.client.head_bucket(Bucket=store.bucket)
        handle, _ = pool.call("open", ticket=wire)
        request = ModelRequest.model_validate(
            pool.call(
                "infer",
                handle=handle,
                name=expert.name,
                instructions=expert.instructions,
                message=message,
            )
        )
        if request.message != message:
            return "invalid_candidate"
        if not checkpoint.begin(1, digest):
            return "model_unknown"
        pool.call("renew", ticket=wire)
        result = await generate(pool, turn, gateway, prompt)
        response = result.response
        if result.outcome != "completed" or not response or not response.is_last:
            return failure(result.outcome)
        if len(response.content) != 1 or not isinstance(response.content[0], TextBlock):
            return "tool_denied"
        text = response.content[0].text
        if not text.strip() or len(text) > 32000:
            return "invalid_candidate"
        candidate = pool.call("complete", handle=handle, text=text)
        state = verified_state(
            candidate, expert, result.request_id, message, text, int(turn.msg.event_id)
        )
        pool.call("renew", ticket=wire)
        pool.call("release", handle=handle)
        handle = None
        if not checkpoint.save(
            1,
            {},
            state,
            on_publish=lambda scope: turn.publish(
                scope, answer=text, request_id=result.request_id
            ),
        ):
            return "model_unknown"
        return "done"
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


def run_once(pool, db, gateway, store):
    ticket = pool.claim()
    if ticket is None:
        return None
    started = monotonic()
    outcome = asyncio.run(execute(pool, db, gateway, store, ticket))
    if outcome != "done":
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


def serve(pool, db, gateway, store, stop, on_result):
    """One trusted driver per slot. Retire a broken pool without replaying a turn."""
    while not stop.is_set():
        result = run_once(pool, db, gateway, store)
        if result:
            on_result(**result)
        else:
            stop.wait(0.12)
        if pool.proc.poll() is not None:
            raise RuntimeError("sandbox process stopped")
