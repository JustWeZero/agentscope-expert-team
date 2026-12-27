from psycopg import Connection
from psycopg.rows import dict_row

from app.identity import Rejected
from contracts.tasks import Blocked, Cancel, Event, EventPage, Snapshot, Task


def snapshot(db: Connection, s: int, root_id: int) -> Snapshot:
    with db.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            """
            SELECT r.conversation_id, r.revision_no, r.stop_epoch, r.state, rev.message,
                   t.task_id, t.attempt_no, t.state AS task_state, t.resource_id, t.version,
                   v.binding_ref, v.revoked_at,
                   (SELECT coalesce(max(e.event_id),0)
                      FROM task a JOIN event e USING (scope_id,task_id)
                      WHERE a.scope_id=r.scope_id AND a.root_id=r.root_id) AS cursor
            FROM root_task r
            JOIN revision rev USING (scope_id,root_id,revision_no)
            JOIN task t USING (scope_id,root_id,revision_no)
            JOIN resource_version v USING (scope_id,resource_id,version)
            WHERE r.scope_id=%s AND r.root_id=%s
            """,
            (s, root_id),
        ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到任务，请检查当前空间。")
    task = Task(
        task_id=str(row["task_id"]),
        attempt_no=row["attempt_no"],
        state=row["task_state"],
        resource_id=str(row["resource_id"]),
        version=row["version"],
        binding_ref=row["binding_ref"],
    )
    actions = []
    blocked = None
    if row["state"] in ("active", "waiting"):
        if row["revoked_at"] is not None:
            blocked = Blocked(
                code="release_revoked",
                reason="该发布版已停用。",
                responsible="预置资源管理员",
                next_step="请联系管理员检查绑定，选择可用版本。",
            )
        if task.state in ("ready", "running", "waiting"):
            actions.append(
                Cancel(
                    command="cancel",
                    revision_no=row["revision_no"],
                    task_id=task.task_id,
                    attempt_no=task.attempt_no,
                    stop_epoch=str(row["stop_epoch"]),
                )
            )
    return Snapshot(
        conversation_id=str(row["conversation_id"]),
        root_id=str(root_id),
        state=row["state"],
        message=row["message"],
        revision_no=row["revision_no"],
        stop_epoch=str(row["stop_epoch"]),
        task=task,
        cursor=str(row["cursor"]),
        blocked=blocked,
        allowed_actions=actions,
        verification=[],
        questions=[],
    )


def events(db: Connection, s: int, root_id: int, after: int, limit: int) -> EventPage:
    rows = db.execute(
        """
        WITH target AS (
            SELECT scope_id,root_id FROM root_task WHERE scope_id=%s AND root_id=%s
        ), history AS NOT MATERIALIZED (
            SELECT e.* FROM target JOIN task USING (scope_id,root_id)
            JOIN event e USING (scope_id,task_id)
        )
        SELECT (SELECT coalesce(max(event_id),0) FROM history),
               (%s=0 OR EXISTS (SELECT FROM history WHERE event_id=%s)),
               page.event_id,page.task_id,page.attempt_no,page.kind,page.occurred_at
        FROM target LEFT JOIN (
            SELECT * FROM history WHERE event_id>%s ORDER BY event_id LIMIT %s
        ) page ON true ORDER BY page.event_id
        """,
        (s, root_id, after, after, after, limit + 1),
    ).fetchall()
    if not rows:
        raise Rejected(404, "not_found", "找不到任务，请检查当前空间。")
    watermark, valid = rows[0][:2]
    if not valid:
        raise Rejected(409, "cursor_invalid", "事件游标已失效，请重新读取快照。")
    page = [
        Event(
            event_id=str(event_id),
            task_id=str(task_id),
            attempt_no=attempt,
            kind=kind,
            occurred_at=at,
        )
        for _, _, event_id, task_id, attempt, kind, at in rows[:limit]
        if event_id is not None
    ]
    return EventPage(
        root_id=str(root_id),
        events=page,
        cursor=page[-1].event_id if page else str(after),
        watermark=str(watermark),
        has_more=len(rows) > limit,
    )
