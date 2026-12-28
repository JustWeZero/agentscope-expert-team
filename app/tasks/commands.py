"""Direct task commands. The caller owns the scoped READ COMMITTED transaction."""

import json
from hashlib import sha256
from uuid import UUID

from psycopg import Connection
from psycopg.errors import NoDataFound, UniqueViolation

from app.identity import Rejected
from contracts.tasks import Cancel, Receipt, Reopen, Reply, Retry, ReviseInput, Submit

_RECEIPT = """
    SELECT command, receipt_id, conversation_id, root_id, input_hash
    FROM receipt JOIN root_task USING (scope_id, root_id)
    JOIN conversation USING (scope_id, conversation_id)
    WHERE scope_id=%s AND command IN ('submit','cancel','reply','retry','revise','reopen')
      AND (command<>'reply' OR state<>'cancelled')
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
    db: Connection,
    s: int,
    body: Submit,
    key: str,
    admission_open: bool,
    *,
    authorize=None,
) -> Receipt:
    return _execute(
        db, s, body, key, admission_open=admission_open, authorize=authorize
    )


def cancel(db: Connection, s: int, root_id: int, body: Cancel, key: str) -> Receipt:
    return _execute(db, s, body, key, root_id=root_id)


def reply(db: Connection, s: int, root_id: int, body: Reply, key: str) -> Receipt:
    if int(body.root_id) != root_id:
        raise Rejected(409, "stale_action", "请回到原问题回答。")
    return _execute(db, s, body, key, root_id=root_id)


def change_attempt(
    db: Connection,
    s: int,
    root_id: int,
    body: Retry | ReviseInput,
    key: str,
    admission_open: bool,
) -> Receipt:
    return _execute(db, s, body, key, root_id=root_id, admission_open=admission_open)


def rename_conversation(
    db: Connection, s: int, conversation_id: int, title: str
) -> None:
    updated = db.execute(
        """UPDATE conversation SET title=%s
           WHERE scope_id=%s AND conversation_id=%s""",
        (title, s, conversation_id),
    )
    if not updated.rowcount:
        raise Rejected(404, "not_found", "找不到会话，请检查当前空间。")


def delete_conversation(db: Connection, s: int, conversation_id: int) -> None:
    if not db.execute(
        "SELECT erase_conversation(%s,%s)", (s, conversation_id)
    ).fetchone()[0]:
        raise Rejected(404, "not_found", "找不到会话，请检查当前空间。")


def _execute(
    db: Connection,
    s: int,
    body: Submit | Cancel | Reply | Retry | ReviseInput | Reopen,
    key: str,
    *,
    admission_open: bool = False,
    authorize=None,
    root_id: int | None = None,
) -> Receipt:
    index = s, body.command, sha256(key.encode("ascii")).digest()
    command = body.model_dump(mode="json")
    if isinstance(body, Submit):
        for field in (
            "mode",
            "draft_id",
            "fingerprint",
            "attachments",
            "instance",
            "read_only",
        ):
            if not command[field]:
                del command[field]
    # Preserve existing receipt digests when the provider default is requested.
    if command.get("effort") == "default":
        del command["effort"]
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
            if isinstance(body, Reopen):
                from app import goals

                if not admission_open:
                    raise Rejected(
                        409, "admission_closed", "任务准入已关闭，请联系部署方。"
                    )
                root_id, conversation_id = goals.create(db, s, body, digest, authorize)
            elif isinstance(body, Submit):
                if body.conversation_id is not None:
                    visible = db.execute(
                        """SELECT coalesce(to_jsonb(c)->>'entry_mode','chat') FROM conversation c WHERE scope_id=%s
                           AND conversation_id=%s FOR UPDATE""",
                        (s, int(body.conversation_id)),
                    ).fetchone()
                    if not visible:
                        raise Rejected(404, "not_found", "找不到会话，请检查当前空间。")
                    if visible[0] == "once" or visible[0] != (body.mode or "chat"):
                        raise Rejected(
                            409,
                            "conversation_mismatch",
                            "此入口需要另开会话并重新选择附件。",
                        )
                if not admission_open:
                    raise Rejected(
                        409, "admission_closed", "任务准入已关闭，请联系部署方。"
                    )
                if authorize is not None:
                    authorize()
                elif (
                    body.mode
                    or body.attachments
                    or body.fingerprint
                    or body.instance
                    or body.read_only
                ):
                    raise Rejected(409, "preview_required", "请先核对本次权限。")
                root_id, conversation_id = _create(db, s, body, digest)
                if body.attachments:
                    from app.conversations.files import bind

                    bind(db, s, body, root_id)
            elif isinstance(body, Reply):
                conversation_id = _answer(db, s, body)
            elif isinstance(body, (Retry, ReviseInput)):
                from app.instances import control

                if not admission_open:
                    raise Rejected(
                        409, "admission_closed", "任务准入已关闭，请联系部署方。"
                    )
                if isinstance(body, Retry):
                    conversation_id = control.retry(db, s, root_id, body)
                else:
                    conversation_id = control.revise(db, s, root_id, body, digest)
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
    except NoDataFound:
        raise Rejected(
            409, "candidate_unavailable", "主管或候选版本已不可用，请重新选择。"
        ) from None
    except UniqueViolation as exc:
        if exc.diag.constraint_name != "one_active_instance_root":
            raise
        if original := _by_key(db, index):
            return _receipt(original, digest)
        raise Rejected(
            409, "instance_busy", "此实例仍有任务在运行，请另开或等待。"
        ) from exc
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


def _answer(db: Connection, s: int, body: Reply) -> int:
    task_id, root_id = int(body.task_id), int(body.root_id)
    current = db.execute(
        """SELECT t.state,r.state,r.conversation_id,v.revoked_at,b.available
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
    state, root_state, cid, revoked, available = current
    if (
        state != "waiting"
        or root_state not in ("waiting", "active")
        or revoked is not None
        or available is False
        or not db.execute(
            """UPDATE question SET answer=%s,closed_at=clock_timestamp()
               WHERE (scope_id,root_id,revision_no,task_id,attempt_no,question_id,wait_version)
                 =(%s,%s,%s,%s,%s,%s,%s) AND closed_at IS NULL""",
            (
                body.answer,
                s,
                root_id,
                body.revision_no,
                task_id,
                body.attempt_no,
                int(body.question_id),
                body.wait_version,
            ),
        ).rowcount
    ):
        raise Rejected(409, "stale_action", "该问题已失效或已回答，请刷新查看。")
    if not db.execute(
        """SELECT 1 FROM question WHERE scope_id=%s AND task_id=%s
           AND attempt_no=%s AND closed_at IS NULL""",
        (s, task_id, body.attempt_no),
    ).fetchone():
        db.execute(
            "UPDATE root_task SET state='active' WHERE scope_id=%s AND root_id=%s AND state='waiting'",
            (s, root_id),
        )
        db.execute(
            "UPDATE task SET state='ready',ready_at=clock_timestamp() WHERE scope_id=%s AND task_id=%s",
            (s, task_id),
        )
    return cid


def _admit(db: Connection, resource_id: int, version: int) -> None:
    status = db.execute(
        "SELECT available AND matching_executor(%s,%s),queue_full FROM admission_status()",
        (resource_id, version),
    ).fetchone()
    if status is None:
        raise Rejected(409, "admission_closed", "任务准入已关闭，请联系部署方。")
    available, queue_full = status
    if not available:
        raise Rejected(503, "executor_unavailable", "暂无可用的执行端，请稍后重试。")
    if queue_full:
        raise Rejected(429, "queue_full", "当前空间的队列已满，请稍后重试。")


def _create(db: Connection, s: int, body: Submit, digest: bytes) -> tuple[int, int]:
    resource_id = int(body.resource_id)
    release = db.execute(
        """
        SELECT v.revoked_at, b.available FROM resource_version v JOIN resource USING (scope_id, resource_id)
        LEFT JOIN preset_release b USING(scope_id,resource_id,version)
        WHERE scope_id=%s AND resource_id=%s AND version=%s AND kind='agent'
        FOR SHARE OF v
        """,
        (s, resource_id, body.version),
    ).fetchone()
    if not release:
        raise Rejected(404, "not_found", "找不到专家版本，请检查当前空间。")
    if release[0] is not None or release[1] is False:
        raise Rejected(
            409, "release_revoked", "该专家版本已撤销，请联系管理员并选择可用版本。"
        )

    _admit(db, resource_id, body.version)
    if body.conversation_id is None and body.mode:
        conversation_id = db.execute(
            "INSERT INTO conversation(scope_id,entry_mode) VALUES (%s,%s) RETURNING conversation_id",
            (s, body.mode),
        ).fetchone()[0]
    elif body.conversation_id is None:
        conversation_id = db.execute(
            "INSERT INTO conversation(scope_id) VALUES (%s) RETURNING conversation_id",
            (s,),
        ).fetchone()[0]
    else:
        conversation_id = int(body.conversation_id)

    instance = None
    if body.instance or body.mode or body.fingerprint:
        from app import instances

        if instances.enabled(db, s, conversation_id):
            instance = instances.select(
                db, s, conversation_id, resource_id, body.version, body.instance
            )

    if body.conversation_id is not None:
        # A new READ COMMITTED statement after locking sees the preceding submit.
        # Legacy unbound task groups may still have concurrent, mixed releases.
        mismatch, busy = db.execute(
            """
            SELECT bool_or((t.resource_id,t.version)<>(%s,%s)),
                   bool_or(r.state IN ('active','waiting'))
            FROM root_task r JOIN task t USING(scope_id,root_id,revision_no)
            LEFT JOIN preset_release b USING(scope_id,resource_id,version)
            WHERE r.scope_id=%s AND r.conversation_id=%s
              AND t.task_id=(SELECT min(a.task_id) FROM task a WHERE
                   (a.scope_id,a.root_id,a.revision_no)=(r.scope_id,r.root_id,r.revision_no))
              AND (%s OR b.resource_id IS NOT NULL)
            """,
            (resource_id, body.version, s, conversation_id, release[1] is not None),
        ).fetchone()
        if mismatch:
            raise Rejected(409, "conversation_mismatch", "切换专家或版本请新建会话。")
        if busy and instance is None:
            raise Rejected(409, "conversation_busy", "上一轮尚未结束，请稍后再试。")

    if instance is not None:
        root_id = db.execute(
            "INSERT INTO root_task(scope_id,conversation_id,instance_id) VALUES (%s,%s,%s) RETURNING root_id",
            (s, conversation_id, instance),
        ).fetchone()[0]
    else:
        root_id = db.execute(
            "INSERT INTO root_task(scope_id,conversation_id) VALUES (%s,%s) RETURNING root_id",
            (s, conversation_id),
        ).fetchone()[0]
    db.execute(
        """
        INSERT INTO revision(scope_id, root_id, revision_no, input_hash, message, effort)
        VALUES (%s,%s,1,%s,%s,%s)
        """,
        (s, root_id, digest, body.message, body.effort),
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
    if body.read_only:
        from app.team.permissions import restrict

        restrict(db, s, root_id)
    _emit(db, s, task_id, 1, "task.submitted", "dispatch", "v1:1:0")
    return root_id, conversation_id


def _stop(db: Connection, s: int, root_id: int, body: Cancel) -> int:
    from app.goals.revision import lock_tree, retire

    task_id = int(body.task_id)
    epoch = int(body.stop_epoch)
    tasks = lock_tree(db, s, root_id, body.revision_no)
    root = db.execute(
        """
        SELECT conversation_id, state, revision_no, stop_epoch FROM root_task r
        JOIN conversation USING(scope_id,conversation_id)
        WHERE scope_id=%s AND root_id=%s FOR UPDATE OF r
        """,
        (s, root_id),
    ).fetchone()
    if not root:
        raise Rejected(404, "not_found", "找不到任务，请检查当前空间。")
    conversation_id, state, revision, stop_epoch = root
    if (
        not tasks
        or tasks[0][:3] != (task_id, body.attempt_no, epoch)
        or tasks[0][3] not in ("ready", "running", "waiting")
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
    retire(db, s, body.revision_no, tasks)
    return conversation_id


def _cancel_dispatch(
    db: Connection, s: int, task_id: int, attempt: int, revision: int, epoch: int
) -> None:
    db.execute(
        """
        UPDATE outbox SET consumed_at=clock_timestamp()
        WHERE scope_id=%s AND task_id=%s AND attempt_no=%s
          AND action='dispatch' AND consumed_at IS NULL
        """,
        (s, task_id, attempt),
    )
    version = f"v1:{revision}:{epoch + 1}"
    _emit(db, s, task_id, attempt, "task.cancelled", "cancel", version)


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
