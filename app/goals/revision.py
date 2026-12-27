"""Fence every live task of one revision before replacing the root or cancelling it."""


def lock_tree(db, sid, root, revision):
    # The graph stop route takes the same task-id order, then the root.
    sql = """SELECT task_id,attempt_no,stop_epoch,state FROM task
             WHERE (scope_id,root_id,revision_no)=(%s,%s,%s)
             ORDER BY task_id FOR UPDATE"""
    args = (sid, root, revision)
    db.execute(sql, args)
    db.execute(
        "SELECT 1 FROM root_task WHERE scope_id=%s AND root_id=%s FOR UPDATE",
        (sid, root),
    )
    # Child admission takes a share lock on the root. A fresh READ COMMITTED
    # statement sees a delegation committed while the first lock was pending.
    return db.execute(sql, args).fetchall()


def retire(db, sid, revision, tasks):
    from app.tasks.commands import _cancel_dispatch

    for task, attempt, epoch, state in tasks:
        if state not in ("ready", "running", "waiting"):
            continue
        db.execute(
            """UPDATE task SET state='cancelled',holder=NULL,claimed_at=NULL,due=NULL
               WHERE (scope_id,task_id)=(%s,%s)""",
            (sid, task),
        )
        _cancel_dispatch(db, sid, task, attempt, revision, epoch)
    # The root update closes every open question (0025) and discards queued
    # guides and follow-ups (0043), without releasing any old write obligations.
