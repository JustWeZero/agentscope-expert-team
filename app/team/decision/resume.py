"""Publish a prepared result only after its submission prerequisites are satisfied."""

from app.checkpoints import Blocked
from app.runner.final_guidance import sealed_text


def submit_sealed(turn, checkpoint):
    from app.tasks.edges import resume

    with turn.authorized():
        if not resume(turn):
            return False
    saved = checkpoint.restore()
    if not saved:
        raise Blocked("missing prepared result")
    with turn.authorized() as scope:
        row = turn.db.execute(
            """SELECT request_id,response_hash FROM model_call
               WHERE (scope_id,task_id,attempt_no,step_no)=(%s,%s,%s,%s)
                 AND call_path='root' AND outcome='completed' AND purpose<>'summary'""",
            (*turn.key, saved.step),
        ).fetchone()
        if not row or not resume(turn):
            raise Blocked("prepared result changed")
        answer = sealed_text(turn, saved, *row)
        turn.publish(scope, request_id=row[0], answer=answer)
    return True
