"""Direct task commands. The caller owns the scoped READ COMMITTED transaction."""

import json
from hashlib import sha256
from uuid import UUID

from psycopg import Connection

from app.identity import Rejected
from contracts.tasks import Cancel, Receipt, Submit

_RECEIPT = """
    SELECT command, receipt_id, conversation_id, root_id, input_hash
    FROM receipt JOIN root_task USING (scope_id, root_id)
    JOIN conversation USING (scope_id, conversation_id)
    WHERE scope_id=%s AND command IN ('submit','cancel')
"""


def _receipt(row: tuple | None, expected: bytes | None = None) -> Receipt:
    if row is None:
        raise Rejected(404, "not_found", "找不到收据，请检查当前空间。")
    command, receipt_id, conversation_id, root_id, input_hash = row
    if expected is not None and input_hash != expected:
        raise Rejected(
            409, "idempotency_conflict", "消息键已用于其他内容，请核对原收据。"
        )
    return Receipt(
        command=command,
        receipt_id=receipt_id,
        conversation_id=str(conversation_id),
        root_id=str(root_id),
    )


def _by_key(db: Connection, index: tuple[int, str, bytes]) -> tuple | None:
    return db.execute(_RECEIPT + " AND command=%s AND key_hash=%s", index).fetchone()


def receipt_by_key(db: Connection, s: int, command: str, key: str) -> Receipt:
    return _receipt(_by_key(db, (s, command, sha256(key.encode("ascii")).digest())))


def receipt_by_id(db: Connection, s: int, receipt_id: UUID) -> Receipt:
    return _receipt(
        db.execute(_RECEIPT + " AND receipt_id=%s", (s, receipt_id)).fetchone()
    )


def submit(
    db: Connection, s: int, body: Submit, key: str, admission_open: bool
) -> Receipt:
    return _execute(db, s, body, key, admission_open=admission_open)


def cancel(db: Connection, s: int, root_id: int, body: Cancel, key: str) -> Receipt:
    return _execute(db, s, body, key, root_id=root_id)


def _execute(
    db: Connection,
    s: int,
    body: Submit | Cancel,
    key: str,
    *,
    admission_open: bool = False,
    root_id: int | None = None,
) -> Receipt:
    index = s, body.command, sha256(key.encode("ascii")).digest()
    command = body.model_dump(mode="json")
    if root_id is not None:
        command["root_id"] = str(root_id)
    canonical = json.dumps(
        command, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    digest = sha256(canonical.encode()).digest()
    if original := _by_key(db, index):
        return _receipt(original, digest)

    try:
        with db.transaction():
            if isinstance(body, Submit):
                _admit(db, admission_open)
                root_id, conversation_id = _create(db, s, body, digest)
            else:
                assert root_id is not None
                conversation_id = _stop(db, s, root_id, body)

            row = db.execute(
                """
                INSERT INTO receipt(scope_id, command, key_hash, input_hash, root_id)
                VALUES (%s,%s,%s,%s,%s)
                ON CONFLICT (scope_id, command, key_hash) DO NOTHING
                RETURNING command, receipt_id, %s::bigint, root_id, input_hash
                """,
                (*index, digest, root_id, conversation_id),
            ).fetchone()
            return _receipt(row)
    except Rejected as exc:
        if exc.status == 404:
            if original := _by_key(db, index):
                return _receipt(original, digest)
            raise
        # RLS hides sealed keys from SELECT. Only the unique index sees them.
        with db.transaction(force_rollback=True):
            unused = db.execute(
                """INSERT INTO receipt(scope_id, command, key_hash, receipt_id)
                   VALUES (%s,%s,%s,NULL) ON CONFLICT DO NOTHING""",
                index,
            ).rowcount
        if unused:
            raise
        return _receipt(_by_key(db, index), digest)


def _admit(db: Connection, admission_open: bool) -> None:
    status = (
        db.execute("SELECT * FROM admission_status()").fetchone()
        if admission_open
        else None
    )
    if status is None:
        raise Rejected(409, "admission_closed", "任务准入已关闭，请联系部署方。")
    available, queue_full = status
    if not available:
        raise Rejected(503, "executor_unavailable", "暂无可用的执行端，请稍后重试。")
    if queue_full:
        raise Rejected(429, "queue_full", "当前空间的队列已满，请稍后重试。")


def _create(db: Connection, s: int, body: Submit, digest: bytes) -> tuple[int, int]:
    if body.conversation_id is None:
        conversation_id = db.execute(
            "INSERT INTO conversation(scope_id) VALUES (%s) RETURNING conversation_id",
            (s,),
        ).fetchone()[0]
    else:
        conversation_id = int(body.conversation_id)
        visible = db.execute(
            "SELECT 1 FROM conversation WHERE scope_id=%s AND conversation_id=%s FOR SHARE",
            (s, conversation_id),
        ).fetchone()
        if not visible:
            raise Rejected(404, "not_found", "找不到会话，请检查当前空间。")

    resource_id = int(body.resource_id)
    release = db.execute(
        """
        SELECT v.revoked_at FROM resource_version v JOIN resource USING (scope_id, resource_id)
        WHERE scope_id=%s AND resource_id=%s AND version=%s AND kind='agent'
        FOR SHARE OF v
        """,
        (s, resource_id, body.version),
    ).fetchone()
    if not release:
        raise Rejected(404, "not_found", "找不到专家版本，请检查当前空间。")
    if release[0] is not None:
        raise Rejected(
            409, "release_revoked", "该专家版本已撤销，请联系管理员并选择可用版本。"
        )

    root_id = db.execute(
        "INSERT INTO root_task(scope_id, conversation_id) VALUES (%s,%s) RETURNING root_id",
        (s, conversation_id),
    ).fetchone()[0]
    db.execute(
        """
        INSERT INTO revision(scope_id, root_id, revision_no, input_hash, message)
        VALUES (%s,%s,1,%s,%s)
        """,
        (s, root_id, digest, body.message),
    )
    task_id = db.execute(
        """
        INSERT INTO task(scope_id, root_id, revision_no, resource_id, version)
        VALUES (%s,%s,1,%s,%s) RETURNING task_id
        """,
        (s, root_id, resource_id, body.version),
    ).fetchone()[0]
    db.execute(
        "INSERT INTO attempt(scope_id, task_id, attempt_no) VALUES (%s,%s,1)",
        (s, task_id),
    )
    _emit(db, s, task_id, 1, "task.submitted", "dispatch", "v1:1:0")
    return root_id, conversation_id


def _stop(db: Connection, s: int, root_id: int, body: Cancel) -> int:
    task_id = int(body.task_id)
    epoch = int(body.stop_epoch)
    task = db.execute(
        """
        SELECT 1 FROM task
        WHERE scope_id=%s AND task_id=%s AND root_id=%s
          AND revision_no=%s AND attempt_no=%s AND stop_epoch=%s
          AND state IN ('ready','running','waiting')
        FOR UPDATE
        """,
        (s, task_id, root_id, body.revision_no, body.attempt_no, epoch),
    ).fetchone()
    root = db.execute(
        """
        SELECT conversation_id, state, revision_no, stop_epoch FROM root_task
        WHERE scope_id=%s AND root_id=%s FOR UPDATE
        """,
        (s, root_id),
    ).fetchone()
    if not root:
        raise Rejected(404, "not_found", "找不到任务，请检查当前空间。")
    conversation_id, state, revision, stop_epoch = root
    if (
        not task
        or state not in ("active", "waiting")
        or revision != body.revision_no
        or stop_epoch != epoch
    ):
        raise Rejected(409, "stale_action", "任务状态已变化，请刷新后重试。")

    db.execute(
        """
        UPDATE root_task SET state='cancelled', stop_epoch=stop_epoch+1
        WHERE scope_id=%s AND root_id=%s
        """,
        (s, root_id),
    )
    db.execute(
        """
        UPDATE task SET state='cancelled', holder=NULL, claimed_at=NULL, due=NULL
        WHERE scope_id=%s AND task_id=%s
        """,
        (s, task_id),
    )
    db.execute(
        """
        UPDATE outbox SET consumed_at=clock_timestamp()
        WHERE scope_id=%s AND task_id=%s AND attempt_no=%s
          AND action='dispatch' AND consumed_at IS NULL
        """,
        (s, task_id, body.attempt_no),
    )
    version = f"v1:{body.revision_no}:{epoch + 1}"
    _emit(db, s, task_id, body.attempt_no, "task.cancelled", "cancel", version)
    return conversation_id


def _emit(
    db: Connection,
    s: int,
    task_id: int,
    attempt: int,
    kind: str,
    action: str,
    version: str,
) -> None:
    db.execute(
        """
        WITH emitted AS (
            INSERT INTO event(scope_id, task_id, attempt_no, kind) VALUES (%s,%s,%s,%s)
            RETURNING scope_id, task_id, attempt_no, event_id
        )
        INSERT INTO outbox(scope_id, task_id, attempt_no, event_id, action, action_version)
        SELECT scope_id, task_id, attempt_no, event_id, %s, %s FROM emitted
        """,
        (s, task_id, attempt, kind, action, version),
    )
    db.execute("SELECT pg_notify('aet_queue', '')")
