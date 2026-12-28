"""Read only the sealed follow-up batch under the current recipient's grants."""

from contracts.models import Blocked


def _inputs(turn):
    rows = turn.db.execute("SELECT * FROM read_summary(%s,%s)", turn.key[:2]).fetchall()
    return tuple((f"任务 {tid} 事件 {event}", answer) for tid, event, answer in rows)


def verify(turn):
    if _inputs(turn) != turn.summary_inputs:
        raise Blocked("binding_revoked")


def prepare_summary(turn, prompt):
    if not turn.db.execute(
        "SELECT 1 FROM supervisor_summary WHERE (scope_id,task_id)=(%s,%s)",
        turn.key[:2],
    ).fetchone():
        return prompt
    sources = _inputs(turn)
    if not sources:
        raise Blocked("binding_revoked")
    turn.summary_inputs = sources
    return prompt.model_copy(update={"documents": (*prompt.documents, *sources)})
