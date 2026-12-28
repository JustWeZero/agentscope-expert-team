"""Reconcile a new lease against the last committed state and the original ledgers."""

import base64
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from app import operations, tools
from app.checkpoints import Blocked, Snapshot
from app.gateway.candidate import last_assistant
from app.gateway.mcp import sealed_dispatch
from app.models.gateway import assistant_hash
from app.tools import native
from contracts.models import Blocked as ModelBlocked
from contracts.models import Prompt


class UnknownOperation(Exception):
    """The original operation has no verified result. Never permit a second send."""


@dataclass(frozen=True)
class Request:
    step: int
    number: int
    purpose: str
    request_id: UUID
    input_hash: bytes
    response_hash: bytes
    reply_id: str | None


@dataclass(frozen=True)
class Resume:
    prompt: Prompt
    snapshot: Snapshot | None = None
    summaries: tuple[Request, ...] = ()


def verify_operations(turn, lookup):
    with turn.authorized() as scope:
        pending = turn.db.execute(
            """SELECT operation_id FROM operation
               WHERE scope_id=%s AND task_id=%s AND receipt_ref IS NULL
               ORDER BY operation_id""",
            turn.key[:2],
        ).fetchall()
    for (op_id,) in pending:
        original = operations.read(turn.db, scope, op_id)
        if original.receipt_ref:
            continue
        if not lookup:
            raise UnknownOperation
        with turn.authorized():
            if original.operation.task_id != turn.key[1]:
                raise UnknownOperation
        if not operations.verify(turn.db, original.operation, lookup).receipt_ref:
            raise UnknownOperation


def _requests(turn):
    rows = turn.db.execute(
        """SELECT m.step_no,m.request_no,m.purpose,m.request_id,m.input_hash,m.response_hash,c.reply_id,
                  m.outcome,c.request_id
           FROM model_call m LEFT JOIN checkpoint c
             USING(scope_id,task_id,attempt_no,call_path,step_no,lease_epoch,request_id,response_hash)
           WHERE m.scope_id=%s AND m.task_id=%s AND m.attempt_no=%s AND m.call_path='root'
             AND m.revision_no=%s AND m.binding_ref=%s ORDER BY m.request_no""",
        (*turn.key, turn.msg.revision_no, turn.msg.binding_ref),
    )
    requests = []
    for row in rows:
        if row[-2] != "completed" or not row[-1]:
            raise ModelBlocked("already_registered")
        requests.append(Request(*row[:-2]))
    return requests


def _tools(turn, expert, prompt, state, generations):
    """Validate all earlier pairs as well as the one still awaiting delivery."""
    last_assistant(state)
    transcript = state.context["transcript"]
    if (
        state.agent_name != expert.name
        or state.agent_state["context"][0]["content"][0]["text"] != prompt.message
        or sum(m["role"] == "assistant" for m in transcript) != len(generations)
    ):
        raise Blocked("wrong reply or input")
    pending = {p.id: p for p in state.pending}
    rows = turn.db.execute(
        """SELECT request_id,step_no,reply_id,call_id,source_id,source_version,input_hash,
                  started_at IS NOT NULL,result_hash,consumed_by,wait_version,ordinal
           FROM tool_call WHERE scope_id=%s AND task_id=%s AND attempt_no=%s
             AND call_path='root' AND step_no>=%s ORDER BY step_no,ordinal""",
        (*turn.key, prompt.step_no),
    ).fetchall()
    assistants = [m for m in transcript if m["role"] == "assistant"]
    frames = [
        (i, assistant, ordinal, call)
        for i, assistant in enumerate(assistants)
        for ordinal, call in enumerate(assistant["tool_calls"])
    ]
    if len(frames) != len(rows):
        raise Blocked("wrong number of tools")
    for (i, assistant, ordinal, call), row in zip(frames, rows, strict=True):
        model = generations[i]
        binding = turn.tools.get(call["function"]["name"])
        if not binding:
            raise tools.Denied
        tools.validate(binding, call)
        if (
            model.reply_id != state.reply_id
            or model.response_hash != assistant_hash(assistant)
            or row[:7]
            != (
                model.request_id,
                model.step,
                state.reply_id,
                call["id"],
                binding.id,
                binding.version,
                tools.digest(binding.source, call),
            )
            or row[11] != ordinal
        ):
            raise Blocked("unverified tool identity")
        current = i == len(generations) - 1
        if current and pending[call["id"]].source != binding.source:
            raise Blocked("wrong tool source")
        result = (state.receipts if current else state.results).get(call["id"])
        if row[7] and row[8] is None:
            if current and result is None:
                if tools.uses_gateway(binding) and sealed_dispatch(
                    turn, call["id"], row[6]
                ):
                    continue
                if isinstance(binding, native.Native) and native.sealed_effect(
                    turn, binding.name, call["id"]
                ):
                    continue
            raise UnknownOperation
        expected = sha256(result.encode()).digest() if result is not None else None
        consumed = None if current else generations[i + 1].request_id
        if row[7:11] != (result is not None, expected, consumed, None):
            raise Blocked("conflicting or missing receipt")


def _history(turn, checkpoint, prompt, summary, generation):
    # prepare() summarizes a contiguous prefix. The next registered prompt
    # independently pins which turns, if any, remained after that prefix.
    text = checkpoint.summary(summary.request_id, summary.response_hash, summary.step)
    for cut in range(len(prompt.history), 0, -1):
        reduced = prompt.model_copy(
            update={"history": prompt.history[cut:], "summary": text}
        )
        if reduced.input_hash() == generation.input_hash:
            turn.compaction = (turn.roots[cut - 1], text, summary.request_id)
            del turn.roots[:cut]
            return reduced
    raise Blocked("history changed since summary")


def restore(turn, checkpoint, expert, prompt, budget, lookup=None):
    """Check every recovery path before reading objects or submitting a sealed decision."""
    if turn.epoch > 1 or turn.msg.attempt_no > 1:
        verify_operations(turn, lookup)
    if turn.epoch == 1:
        return Resume(prompt)
    if turn.delegated:
        from app.team.decision.resume import submit_sealed

        if submit_sealed(turn, checkpoint):
            return None
    from app.runner import final_guidance

    guided = final_guidance.restore(turn, checkpoint, prompt, budget)
    if guided is not None:
        return guided
    saved = checkpoint.restore()
    with turn.authorized():
        requests = _requests(turn)
        offset = turn.decision.previous_step if getattr(turn, "decision", None) else 0
        if offset:
            if not saved or not any(
                r.step == offset and r.number == turn.decision.previous_request
                for r in requests
            ):
                raise Blocked("missing prior decision")
            requests = [r for r in requests if r.step > offset]
            prompt = prompt.model_copy(
                update={
                    "purpose": "continuation",
                    "step_no": offset + 1,
                    "request_no": turn.decision.previous_request + 1,
                }
            )
        guides = {}
        if turn.instance_id is not None:
            from app.instances.guidance import sealed

            guides = {
                request.request_id: sealed(turn.db, request.request_id)
                for request in requests
            }
        steps = turn.db.execute(
            """SELECT step_no FROM step WHERE scope_id=%s AND task_id=%s
               AND attempt_no=%s AND call_path='root' ORDER BY step_no""",
            turn.key,
        ).fetchall()
        if not saved and not requests and not steps:
            return Resume(prompt)
        if steps != [(i,) for i in range(1, len(steps) + 1)]:
            raise Blocked("missing step")
        if offset and not requests:
            if (
                saved.step != offset
                or saved.state.pending
                or saved.state.watermark != int(turn.msg.event_id)
            ):
                raise Blocked("stale decision")
            budget.restore(saved, len(steps))
            turn.files = saved.files
            return Resume(prompt, saved)
        generations = [m for m in requests if m.purpose != "summary"]
        if saved:
            state = saved.state
            if (
                not requests
                or state.context["request_id"] != str(requests[-1].request_id)
                or state.watermark != int(turn.msg.event_id)
                or state.wait_version
            ):
                raise Blocked("stale checkpoint")
            if generations:
                _tools(turn, expert, prompt, state, generations)
                if state.context.get(
                    "pending_request_id", state.context["request_id"]
                ) != str(generations[-1].request_id):
                    raise Blocked("wrong pending generation")
            elif state.agent_state or state.pending or state.receipts or state.results:
                raise Blocked("summary without original generation")
        elif requests:
            raise ModelBlocked("already_registered")
        budget.restore(saved, len(steps))
    if not saved:
        return Resume(prompt)
    turn.files = saved.files
    step = offset + 1
    exchanges = []
    summaries = []
    first_number = prompt.request_no
    for number, request in enumerate(requests, first_number):
        if request.number != number or request.step != step:
            raise Blocked("model sequence changed")
        step += 1
        if request.purpose == "summary":
            summaries.append(request)
            continue
        prompt = prompt.model_copy(
            update={"guides": guides.get(request.request_id, ())}
        )
        if summaries:
            prompt = _history(turn, checkpoint, prompt, summaries[-1], request)
            summaries.clear()
        if (
            request.purpose != prompt.purpose
            or request.input_hash != prompt.input_hash()
        ):
            raise Blocked("model input changed")
        transcript = state.context["transcript"]
        size = len(transcript[len(exchanges)]["tool_calls"])
        exchanges = transcript[: len(exchanges) + size + 1]
        if exchanges[-1]["role"] == "tool" or state.receipts:
            step += 1
        prompt = prompt.model_copy(
            update={
                "purpose": "continuation",
                "exchanges": tuple(exchanges),
                "retry_of": None,
                "guides": (),
            }
        )
    if saved.step != step - 1:
        raise Blocked("unexpected recovery head")
    if summaries:
        if (
            sha256(state.context["summary"].encode()).digest()
            != summaries[-1].response_hash
        ):
            raise Blocked("wrong summary")
        step -= len(summaries)
    if generations and not state.receipts:
        step += 1
    return Resume(
        prompt.model_copy(
            update={
                "step_no": step,
                "request_no": first_number + len(requests) - len(summaries),
            }
        ),
        saved,
        tuple(summaries),
    )


def restore_files(pool, handle, saved):
    for path, data in saved.files.items():
        pin = saved.file_version(path)
        if (
            handle["owner"] != pin.owner.model_dump(mode="json")
            or pin.size != len(data)
            or pin.sha256 != sha256(data).hexdigest()
        ):
            raise Blocked("wrong file version")
        pool.call(
            "write", handle=handle, path=path, data=base64.b64encode(data).decode()
        )
        actual = pool.call("read", handle=handle, path=path)
        if base64.b64decode(actual, validate=True) != data:
            raise Blocked("file restore failed")
