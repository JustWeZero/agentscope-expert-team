"""Dependency gates run in the current lease or batch admission transaction."""

from contracts.models import Blocked


def status(db, key, phase="submit_after"):
    return db.execute("SELECT barrier_status(%s,%s,%s,%s)", (*key, phase)).fetchone()[0]


def park(db, key, phase):
    from app.team.budget import pause_dependency

    db.execute(
        """INSERT INTO delegation_wait(scope_id,task_id,attempt_no,phase)
               VALUES (%s,%s,%s,%s)""",
        (*key, phase),
    )
    if (
        db.execute(
            """UPDATE task SET state='waiting',holder=NULL,claimed_at=NULL,due=NULL
                   WHERE (scope_id,task_id,attempt_no)=(%s,%s,%s) AND state=%s""",
            (*key, "ready" if phase == "start_after" else "running"),
        ).rowcount
        != 1
    ):
        raise Blocked("execution_revoked")
    pause_dependency(db, *key[:2])
    db.execute(
        """INSERT INTO event(scope_id,task_id,attempt_no,kind) VALUES (%s,%s,%s,'task.waiting')""",
        key,
    )


def defer(turn) -> bool:
    """Pause an already sealed child until all submission dependencies succeed."""
    gate = status(turn.db, turn.key)
    if gate == "blocked":
        raise Blocked("forbidden")
    if gate == "ready":
        return False
    park(turn.db, turn.key, "submit_after")
    return True


def resume(turn) -> bool:
    """Only a released submission wait has a sealed answer to publish."""
    if not turn.db.execute(
        """SELECT 1 FROM delegation_wait WHERE
             (scope_id,task_id,attempt_no)=(%s,%s,%s) AND phase='submit_after'
             AND released_at IS NOT NULL""",
        turn.key,
    ).fetchone():
        return False
    if status(turn.db, turn.key) != "ready":
        raise Blocked("forbidden")
    return True
