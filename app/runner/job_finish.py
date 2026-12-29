from app.checkpoints import children
from app.tools.results import clean, encode
from app.waits import resume
from contracts.tools.native import ChildRead

from . import subcalls


def inventory(turn):
    return turn.db.execute(
        """SELECT job_id,call_path,state,error,delivered_at,result_version FROM external_job
           WHERE (scope_id,task_id,attempt_no,revision_no)=(%s,%s,%s,%s)
             AND receipt_id IS NOT NULL
           ORDER BY created_at,job_id""",
        (*turn.key, turn.msg.revision_no),
    ).fetchall()


def needs_review(turn):
    return any(
        state != "succeeded" or delivered_at is None for _, _, state, _, delivered_at, _ in inventory(turn)
    )


def park(turn, step, state):
    waits = [
        resume.Item(f"finish:{job_id}", "job", job_id=job_id)
        for job_id, _, status, _, _, _ in inventory(turn)
        if status in ("accepted", "running")
    ]
    if not waits:
        return False
    resume.park(turn, step, state, lambda _: waits)
    return True


async def continuation(turn, checkpoint, prompt, step, number):
    from app.jobs import native as jobs

    with turn.authorized() as scope:
        records = inventory(turn)
        answers = turn.db.execute(
            """SELECT text,answer FROM question
               WHERE (scope_id,task_id,attempt_no,revision_no,recipient_id)=(%s,%s,%s,%s,%s)
                 AND answer IS NOT NULL ORDER BY question_id""",
            (*turn.key, turn.msg.revision_no, scope.principal_id),
        ).fetchall()
    entries = []
    available = 0
    child_paths = []
    for job_id, path, status, error, _, version in records:
        item = {"job_id": str(job_id), "version": version, "state": status}
        if status == "succeeded":
            if path == "root":
                result = await jobs.read(turn, job_id)
            else:
                with turn.authorized():
                    _, delivered = children.job(turn, path)
                result = await subcalls.read(
                    turn,
                    checkpoint,
                    ChildRead(child_id=path),
                    allow_delivered=True,
                )
                if delivered is None:
                    child_paths.append(path)
            if result.get("kind") == "job_result":
                available += 1
                item["text"] = result["text"][: max(160, 3200 // len(records))]
                if result.get("next_cursor") or result.get("truncated") or item["text"] != result["text"]:
                    item["truncated"] = True
            else:
                item["error"] = result.get("error", "job_result_unavailable")
        else:
            item["error"] = error or status
        entries.append(item)
    if not available:
        with turn.authorized() as scope:
            turn._record("job.unmet", encode(clean(entries)))
            turn.publish(scope, reason="model_incomplete")
        return None
    turn.job_reviewed = True
    turn.job_partial = available < len(records)
    turn.job_delivery_paths = child_paths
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
            "guides": (),
            "final_draft": None,
            "job_evidence": encode(clean(entries)),
            "job_answers": tuple(answers),
        }
    )
