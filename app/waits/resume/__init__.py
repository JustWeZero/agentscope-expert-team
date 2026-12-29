from dataclasses import dataclass
from uuid import UUID

from app.checkpoints import Blocked


@dataclass(frozen=True)
class Item:
    call_id: str
    kind: str
    question_id: int | None = None
    job_id: UUID | None = None
    blocking: bool = True


def scan(db, *, limit=32):
    """Requeue eligible tasks on an idle scheduler connection."""
    return db.execute("SELECT scan_execution_waits(%s)", (limit,)).fetchone()[0]


def wake_answer(db, scope_id, task_id, attempt_no, version):
    """Return whether this answer belongs to a versioned wait, even if other items remain."""
    key = (scope_id, task_id, attempt_no, version)
    if not db.execute(
        """SELECT 1 FROM execution_wait
           WHERE (scope_id,task_id,attempt_no,wait_version)=(%s,%s,%s,%s)""",
        key,
    ).fetchone():
        return False
    db.execute("SELECT wake_execution_wait(%s,%s,%s,%s)", key)
    return True


def park(turn, step, state, build):
    """Run under the active lease. build(version) registers questions in the same transaction."""
    db = turn.db
    root = int(turn.msg.root_id)
    version = db.execute(
        """SELECT coalesce(max(wait_version),0)+1 FROM execution_wait
           WHERE (scope_id,task_id,attempt_no)=(%s,%s,%s)""",
        turn.key,
    ).fetchone()[0]
    if not db.execute(
        """INSERT INTO execution_wait (scope_id,task_id,attempt_no,wait_version,root_id,
               revision_no,checkpoint_step,manifest_hash,input_watermark,remaining_steps,remaining_ms,parked_epoch)
           SELECT scope_id,task_id,attempt_no,%s,%s,%s,step_no,sha256,%s,%s,%s,%s
           FROM current_checkpoint WHERE (scope_id,task_id,attempt_no,call_path,step_no)
               =(%s,%s,%s,'root',%s) RETURNING wait_version""",
        (
            version,
            root,
            turn.msg.revision_no,
            state.watermark,
            state.remaining,
            state.remaining_ms,
            turn.epoch,
            *turn.key,
            step,
        ),
    ).fetchone():
        raise Blocked("missing wait checkpoint")
    turn.close("waiting")
    items = build(version)
    if not items:
        raise Blocked("empty wait")
    explicit = {item.job_id for item in items}
    outstanding = db.execute(
        """SELECT job_id FROM external_job WHERE (scope_id,task_id,attempt_no,revision_no)
                =(%s,%s,%s,%s) AND state IN ('accepted','running')""",
        (*turn.key, turn.msg.revision_no),
    ).fetchall()
    items.extend(
        Item(f"external:{job_id}", "job", job_id=job_id, blocking=False)
        for (job_id,) in outstanding
        if job_id not in explicit
    )
    with db.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO execution_wait_item
               (scope_id,task_id,attempt_no,wait_version,call_id,kind,question_id,job_id,blocking)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            [
                (
                    *turn.key,
                    version,
                    item.call_id,
                    item.kind,
                    item.question_id,
                    item.job_id,
                    item.blocking,
                )
                for item in items
            ],
        )
    return version


def claim(turn, snapshot):
    """Fence a new owner against the wait's dispatch epoch, checkpoint, and input."""
    with turn.authorized():
        row = turn.db.execute(
            """SELECT w.wait_version,w.checkpoint_step,w.input_watermark,w.parked_epoch,
                      w.ready_at,w.resumed_epoch,w.manifest_hash=c.sha256
               FROM execution_wait w
               LEFT JOIN current_checkpoint c ON (c.scope_id,c.task_id,c.attempt_no,c.call_path) =
                   (w.scope_id,w.task_id,w.attempt_no,'root')
               WHERE (w.scope_id,w.task_id,w.attempt_no,w.revision_no,w.root_id)
                    =(%s,%s,%s,%s,%s)
                 AND (c.call_path='root' OR c.call_path IS NULL)
               ORDER BY w.wait_version DESC LIMIT 1""",
            (*turn.key, turn.msg.revision_no, int(turn.msg.root_id)),
        ).fetchone()
        if not row:
            return None
        version, step, watermark, epoch, ready, resumed, same_manifest = row
        if resumed is not None and snapshot and snapshot.step > step:
            return None
        if (
            not snapshot
            or snapshot.step != step
            or not same_manifest
            or watermark != snapshot.state.watermark
            or watermark != int(turn.msg.event_id)
            or not ready
            or epoch >= turn.epoch
            or (resumed is not None and resumed > turn.epoch)
        ):
            raise Blocked("stale wait checkpoint")
        if (
            resumed is None
            and turn.db.execute(
                """UPDATE execution_wait SET resumed_epoch=%s
               WHERE (scope_id,task_id,attempt_no,wait_version)=(%s,%s,%s,%s)
                 AND resumed_epoch IS NULL AND ready_at IS NOT NULL""",
                (turn.epoch, *turn.key, version),
            ).rowcount
            != 1
        ):
            raise Blocked("stale wait version")
        return version


def yielded(turn, call_id):
    return (
        turn.db.execute(
            """SELECT 1 FROM execution_wait_item i JOIN execution_wait w
             USING (scope_id,task_id,attempt_no,wait_version)
           WHERE (i.scope_id,i.task_id,i.attempt_no,i.call_id)=(%s,%s,%s,%s)
             AND i.kind='yield' AND w.resumed_epoch IS NOT NULL""",
            (*turn.key, call_id),
        ).fetchone()
        is not None
    )
