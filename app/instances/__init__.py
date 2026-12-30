"""Scope-bound logical instances and their independent turn histories."""

from app.identity import Rejected
from contracts.tasks import InstanceSelection


def enabled(db, scope_id: int, conversation: int) -> bool:
    row = db.execute(
        "SELECT trial_id IS NULL FROM conversation WHERE (scope_id,conversation_id)=(%s,%s)",
        (scope_id, conversation),
    ).fetchone()
    return bool(row and row[0])


def busy(db, scope_id: int, instance_id: int) -> bool:
    return db.execute(
        """SELECT EXISTS (SELECT FROM root_task WHERE (scope_id,instance_id)=(%s,%s)
             AND state IN ('active','waiting'))""",
        (scope_id, instance_id),
    ).fetchone()[0]


def reusable(
    db,
    scope_id: int,
    conversation: int,
    resource: int,
    version: int,
    selection: InstanceSelection | None,
) -> int | None:
    # The conversation lock serializes automatic selection and explicit reuse.
    mode = selection.mode if selection else "auto"
    if mode == "reuse":
        row = db.execute(
            """SELECT i.resource_id,i.version,EXISTS (SELECT FROM root_task r
                   WHERE (r.scope_id,r.instance_id)=(i.scope_id,i.instance_id) AND r.state IN ('active','waiting'))
               FROM chat_instance i WHERE (i.scope_id,i.conversation_id,i.instance_id)=(%s,%s,%s)
                 AND EXISTS (SELECT FROM root_task r WHERE (r.scope_id,r.instance_id)=(i.scope_id,i.instance_id))""",
            (scope_id, conversation, int(selection.id)),
        ).fetchone()
        if not row or row[:2] != (resource, version):
            raise Rejected(
                409, "instance_unavailable", "实例已失效或与当前发布版不匹配。"
            )
        if row[2]:
            raise Rejected(409, "instance_busy", "此实例仍有任务在运行，请另开或等待。")
        return int(selection.id)
    if mode == "auto":
        found = db.execute(
            """SELECT i.instance_id FROM chat_instance i
               WHERE (i.scope_id,i.conversation_id,i.resource_id,i.version)=(%s,%s,%s,%s)
                 AND EXISTS (SELECT FROM root_task r WHERE (r.scope_id,r.instance_id)=(i.scope_id,i.instance_id))
                 AND NOT EXISTS (SELECT FROM root_task r
                   WHERE (r.scope_id,r.instance_id)=(i.scope_id,i.instance_id) AND r.state IN ('active','waiting'))
               ORDER BY i.instance_id DESC LIMIT 1""",
            (scope_id, conversation, resource, version),
        ).fetchone()
        if found:
            return found[0]
    return None


def select(
    db,
    scope_id: int,
    conversation: int,
    resource: int,
    version: int,
    selection: InstanceSelection | None,
) -> int:
    found = reusable(db, scope_id, conversation, resource, version, selection)
    if found is not None:
        return found
    return db.execute(
        """INSERT INTO chat_instance(scope_id,conversation_id,resource_id,version)
           VALUES (%s,%s,%s,%s) RETURNING instance_id""",
        (scope_id, conversation, resource, version),
    ).fetchone()[0]


def items(db, scope_id: int, conversation: int, resource: int, version: int):
    if not enabled(db, scope_id, conversation):
        raise Rejected(404, "not_found", "找不到此会话，请检查当前空间。")
    rows = db.execute(
        """SELECT i.instance_id,i.resource_id,i.version,coalesce(p.available,false),
                  EXISTS (SELECT FROM root_task r WHERE (r.scope_id,r.instance_id)=(i.scope_id,i.instance_id)
                    AND r.state IN ('active','waiting')) AS busy
           FROM chat_instance i LEFT JOIN preset_release p USING(scope_id,resource_id,version)
           WHERE (i.scope_id,i.conversation_id)=(%s,%s)
             AND EXISTS (SELECT FROM root_task r WHERE (r.scope_id,r.instance_id)=(i.scope_id,i.instance_id))
           ORDER BY i.instance_id DESC""",
        (scope_id, conversation),
    )
    return {
        "items": [
            {
                "id": str(i),
                "conversation_id": str(conversation),
                "resource_id": str(r),
                "version": v,
                "status": ("busy" if busy else "idle") if available else "unavailable",
                "compatible": available and (r, v) == (resource, version),
            }
            for i, r, v, available, busy in rows
        ]
    }
