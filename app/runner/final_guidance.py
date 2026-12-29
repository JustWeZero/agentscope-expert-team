"""Resume a sealed candidate if new guidance arrived before its final commit."""

from hashlib import sha256
from uuid import UUID

from agentscope.message import TextBlock
from agentscope.state import AgentState

from app.checkpoints import Blocked as CheckpointError
from app.gateway.candidate import last_assistant
from app.instances import guidance
from contracts.models import Blocked

from .recovery import Resume


def defer(turn, step, request_id):
    if turn.instance_id is None:
        return None
    records = guidance.queued(turn.db, turn.msg)
    if not records:
        return None
    through = int(records[-1][0])
    turn.db.execute(
        """INSERT INTO guide_finalization(scope_id,task_id,attempt_no,step_no,request_id,through_input_id)
           VALUES(%s,%s,%s,%s,%s,%s)""",
        (*turn.key, step, request_id, through),
    )
    return through


def next_prompt(turn, prompt, text, step, number, through):
    guides = guidance.queued(turn.db, turn.msg, through)
    if not guides:
        raise Blocked("ledger_conflict")
    return prompt.model_copy(
        update={
            "step_no": step + 1,
            "request_no": number + 1,
            "purpose": "continuation",
            "retry_of": None,
            "history": (),
            "summary": None,
            "tools": (),
            "exchanges": (),
            "final_draft": text,
            "job_evidence": None,
            "job_answers": (),
            "guides": guides,
        }
    )


def sealed_text(turn, saved, request_id, digest):
    state = saved.state
    if (
        state.pending
        or state.wait_version
        or state.watermark != int(turn.msg.event_id)
        or state.context.get("request_id") != str(request_id)
        or state.agent_state is None
    ):
        raise CheckpointError("wrong final candidate")
    if "transcript" in state.context:
        final = last_assistant(state)
        text = final["content"] if not final.get("tool_calls") else None
    else:
        reply = AgentState.model_validate(state.agent_state).get_reply_message()
        if (
            not reply
            or len(reply.content) != 1
            or not isinstance(reply.content[0], TextBlock)
        ):
            raise CheckpointError("missing final text")
        text = reply.content[0].text
    if not text:
        raise CheckpointError("missing final text")
    if sha256(text.encode()).digest() != digest:
        raise CheckpointError("unverified final text")

    return text


def restore(turn, checkpoint, prompt, budget):
    if turn.instance_id is None or turn.epoch == 1:
        return None
    with turn.authorized():
        row = turn.db.execute(
            """SELECT g.step_no,g.request_id,g.through_input_id,m.request_no,m.response_hash,
                      EXISTS (SELECT FROM model_call later WHERE (later.scope_id,later.task_id,later.attempt_no,later.call_path)=
                              (m.scope_id,m.task_id,m.attempt_no,m.call_path) AND later.request_no>m.request_no)
               FROM guide_finalization g JOIN model_call m USING(scope_id,task_id,attempt_no,step_no,request_id)
               WHERE (g.scope_id,g.task_id,g.attempt_no)=(%s,%s,%s) AND m.call_path='root' AND m.outcome='completed'
               ORDER BY g.step_no DESC LIMIT 1""",
            turn.key,
        ).fetchone()
    if not row:
        return None
    step, request_id, through, number, digest, later = row
    if later:
        raise Blocked("already_registered")
    saved = checkpoint.restore()
    if not saved or saved.step != step:
        raise CheckpointError("missing final candidate")
    state = saved.state
    text = sealed_text(turn, saved, request_id, digest)

    with turn.authorized():
        steps = turn.db.execute(
            "SELECT count(*) FROM step WHERE (scope_id,task_id,attempt_no,call_path)=(%s,%s,%s,'root')",
            turn.key,
        ).fetchone()[0]
        budget.restore(saved, steps)
        prompt = next_prompt(turn, prompt, text, step, number, through)
    if compaction := state.context.get("final_compaction"):
        root, summary, summary_request = compaction
        turn.compaction = (root, summary, UUID(summary_request))
    turn.files = saved.files
    return Resume(prompt, saved)
