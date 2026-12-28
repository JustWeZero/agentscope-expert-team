"""Scope and serialize commands addressed to an open question."""

from psycopg import Connection

from app.identity import Rejected
from contracts.tasks import QuestionKey


def lock_question(db: Connection, s: int, root_id: int, body: QuestionKey) -> tuple:
    if int(body.root_id) != root_id:
        raise Rejected(409, "stale_action", "请回到原问题操作。")
    task_id = int(body.task_id)
    current = db.execute(
        """SELECT t.state,r.state,r.conversation_id,v.revoked_at,b.available,r.stop_epoch,to_jsonb(r)->>'instance_id'
           FROM task t JOIN root_task r USING(scope_id,root_id,revision_no,stop_epoch)
           JOIN resource_version v USING(scope_id,resource_id,version)
           LEFT JOIN preset_release b USING(scope_id,resource_id,version)
           WHERE (scope_id,root_id,task_id,revision_no,attempt_no)=(%s,%s,%s,%s,%s)
           FOR UPDATE OF t,r FOR SHARE OF v""",
        (s, root_id, task_id, body.revision_no, body.attempt_no),
    ).fetchone()
    if not current:
        if not db.execute(
            "SELECT 1 FROM root_task WHERE scope_id=%s AND root_id=%s", (s, root_id)
        ).fetchone():
            raise Rejected(404, "not_found", "找不到任务，请检查当前空间。")
        raise Rejected(409, "stale_action", "问题已变化，请刷新后重试。")
    state, root_state, cid, revoked, available, epoch, instance = current
    if (
        state != "waiting"
        or root_state not in ("waiting", "active")
        or revoked is not None
        or available is False
        or not db.execute(
            """SELECT 1 FROM question
               WHERE (scope_id,root_id,revision_no,task_id,attempt_no,question_id,wait_version)
                 =(%s,%s,%s,%s,%s,%s,%s) AND closed_at IS NULL FOR UPDATE""",
            (
                s,
                root_id,
                body.revision_no,
                task_id,
                body.attempt_no,
                int(body.question_id),
                body.wait_version,
            ),
        ).fetchone()
    ):
        raise Rejected(409, "stale_action", "该问题已失效或已回答，请刷新查看。")
    return cid, epoch, instance
