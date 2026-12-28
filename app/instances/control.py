"""Revision, retry and in-flight input commands for a fixed native instance."""

from hashlib import sha256

from psycopg.rows import dict_row

from app.identity import Rejected
from app.instances import busy
from contracts.tasks import (
    AttemptState,
    FollowUp,
    Guide,
    InputReceipt,
    QuestionGuideInput,
    Retry,
    Revise,
)

MAX_RETRIES = 3
_INPUT = """SELECT input_id,root_id,kind,message,state,child_root_id,input_hash
            FROM instance_input WHERE scope_id=%s"""


def _current(db, scope_id, root_id, body):
    params = (
        scope_id,
        root_id,
        int(body.task_id),
        body.revision_no,
        body.attempt_no,
        int(body.stop_epoch),
    )
    with db.cursor(row_factory=dict_row) as cursor:
        task = cursor.execute(
            """SELECT t.task_id,t.resource_id,t.version,t.state FROM task t
               WHERE (t.scope_id,t.root_id,t.task_id,t.revision_no,t.attempt_no,t.stop_epoch)=(%s,%s,%s,%s,%s,%s)
                 AND t.task_id=(SELECT min(a.task_id) FROM task a WHERE
                     (a.scope_id,a.root_id,a.revision_no)=(t.scope_id,t.root_id,t.revision_no))
               FOR UPDATE""",
            params,
        ).fetchone()
        root = cursor.execute(
            """SELECT r.conversation_id,r.instance_id,r.state AS root_state,r.revision_no,r.stop_epoch,c.entry_mode
               FROM root_task r JOIN conversation c USING(scope_id,conversation_id)
               WHERE (r.scope_id,r.root_id)=(%s,%s) FOR UPDATE OF r""",
            (scope_id, root_id),
        ).fetchone()
        if not root:
            raise Rejected(404, "not_found", "找不到任务，请检查当前空间。")
        if (
            not root["instance_id"]
            or not task
            or (root["revision_no"], root["stop_epoch"])
            != (body.revision_no, int(body.stop_epoch))
        ):
            raise Rejected(
                409, "stale_action", "任务、修订或尝试已变化，请刷新后重试。"
            )
        target = cursor.execute(
            "SELECT instance_target_kind(%s,%s,%s) AS kind",
            (scope_id, task["resource_id"], task["version"]),
        ).fetchone()
        if not target["kind"]:
            raise Rejected(
                409, "release_revoked", "原绑定已不可用，请选择可用版本另开。"
            )
        if target["kind"] != "native" and not (
            target["kind"] == "supervisor" and body.command in ("revise", "guide")
        ):
            raise Rejected(
                409, "instance_unsupported", "当前仅原生专家支持此实例操作。"
            )
        return root | task


def _available(db, scope_id, task):
    from app.tasks.commands import _admit

    _admit(db, task["resource_id"], task["version"])


def retry_remaining(db, scope_id, root_id):
    remaining = db.execute(
        """SELECT coalesce(b.retries,%s)-(
        SELECT count(*) FROM instance_retry i WHERE (i.scope_id,i.root_id)=(r.scope_id,r.root_id)
        AND (b.root_id IS NULL OR i.task_id=(SELECT min(t.task_id) FROM task t
            WHERE (t.scope_id,t.root_id,t.revision_no)=(r.scope_id,r.root_id,r.revision_no))))
        FROM root_task r LEFT JOIN team_budget b USING(scope_id,root_id)
        WHERE (r.scope_id,r.root_id)=(%s,%s)""",
        (MAX_RETRIES, scope_id, root_id),
    ).fetchone()
    return max(0, remaining[0]) if remaining else 0


def _retry_source(db, scope_id, task, number):
    return db.execute(
        """SELECT request_id,request_no FROM retryable_initial(%s,%s,%s)
           WHERE NOT EXISTS (SELECT FROM team_clock_status(%s,%s) WHERE goal_remaining_ms<=0)""",
        (scope_id, task, number, scope_id, task),
    ).fetchone()


def retry(db, scope_id, root_id, body):
    from app.tasks.commands import _emit

    row = _current(db, scope_id, root_id, body)
    source = _retry_source(db, scope_id, row["task_id"], body.attempt_no)
    if (
        row["root_state"] != "failed"
        or not source
        or retry_remaining(db, scope_id, root_id) == 0
    ):
        raise Rejected(409, "retry_unavailable", "此尝试不能安全重试，请检查失败原因。")
    if busy(db, scope_id, row["instance_id"]):
        raise Rejected(409, "instance_busy", "此实例仍有任务在运行，请另开或等待。")
    _available(db, scope_id, row)
    task = row["task_id"]
    attempt = body.attempt_no + 1
    db.execute(
        "INSERT INTO attempt(scope_id,task_id,attempt_no) VALUES (%s,%s,%s)",
        (scope_id, task, attempt),
    )
    db.execute(
        "INSERT INTO instance_retry(scope_id,task_id,attempt_no,root_id,request_id) VALUES (%s,%s,%s,%s,%s)",
        (scope_id, task, attempt, root_id, source[0]),
    )
    db.execute(
        "UPDATE root_task SET state='active' WHERE (scope_id,root_id)=(%s,%s)",
        (scope_id, root_id),
    )
    db.execute(
        "UPDATE task SET attempt_no=%s,state='ready',ready_at=clock_timestamp() WHERE (scope_id,task_id)=(%s,%s)",
        (attempt, scope_id, task),
    )
    _emit(
        db,
        scope_id,
        task,
        attempt,
        "task.submitted",
        "dispatch",
        f"v1:{body.revision_no}:{body.stop_epoch}",
    )
    return row["conversation_id"]


def revise(db, scope_id, root_id, body, digest):
    from app.goals.revision import lock_tree, retire
    from app.tasks.commands import _emit

    old = lock_tree(db, scope_id, root_id, body.revision_no)
    row = _current(db, scope_id, root_id, body)
    if row["root_state"] not in ("active", "waiting"):
        raise Rejected(409, "stale_action", "已结束的任务请另开。")
    if db.execute(
        "SELECT 1 FROM pending_writes WHERE (scope_id,root_id)=(%s,%s) LIMIT 1",
        (scope_id, root_id),
    ).fetchone():
        raise Rejected(409, "revision_blocked", "请先核实原任务未决的远端操作。")
    _available(db, scope_id, row)
    revision, epoch, task = (
        body.revision_no + 1,
        int(body.stop_epoch) + 1,
        row["task_id"],
    )
    retire(db, scope_id, body.revision_no, old)
    db.execute(
        """INSERT INTO revision(scope_id,root_id,revision_no,input_hash,message,effort)
           SELECT scope_id,root_id,%s,%s,%s,effort FROM revision WHERE (scope_id,root_id,revision_no)=(%s,%s,%s)""",
        (revision, digest, body.message, scope_id, root_id, body.revision_no),
    )
    db.execute(
        """INSERT INTO revision_input_source(scope_id,root_id,revision_no,source_revision)
           VALUES(%s,%s,%s,coalesce((SELECT source_revision FROM revision_input_source
              WHERE (scope_id,root_id,revision_no)=(%s,%s,%s)),%s))""",
        (
            scope_id,
            root_id,
            revision,
            scope_id,
            root_id,
            body.revision_no,
            body.revision_no,
        ),
    )
    db.execute(
        "UPDATE root_task SET revision_no=%s,stop_epoch=%s,state='active' WHERE (scope_id,root_id)=(%s,%s)",
        (revision, epoch, scope_id, root_id),
    )
    replacement = db.execute(
        """INSERT INTO task(scope_id,root_id,revision_no,stop_epoch,resource_id,version)
           VALUES(%s,%s,%s,%s,%s,%s) RETURNING task_id""",
        (scope_id, root_id, revision, epoch, row["resource_id"], row["version"]),
    ).fetchone()[0]
    db.execute(
        "INSERT INTO attempt(scope_id,task_id,attempt_no) VALUES (%s,%s,1)",
        (scope_id, replacement),
    )
    db.execute("SELECT carry_revision_budget(%s,%s,%s)", (scope_id, task, replacement))
    _emit(
        db,
        scope_id,
        replacement,
        1,
        "task.submitted",
        "dispatch",
        f"v1:{revision}:{epoch}",
    )
    return row["conversation_id"]


def _input_receipt(row):
    i, root, kind, text, state, child, _ = row
    return InputReceipt(
        id=str(i),
        root_id=str(root),
        kind=kind,
        message=text,
        state=state,
        child_root_id=str(child) if child else None,
    )


def input_by_key(db, scope_id, command, key):
    return db.execute(
        _INPUT + " AND kind=%s AND key_hash=%s",
        (scope_id, command, sha256(key.encode("ascii")).digest()),
    ).fetchone()


def find_input(db, scope_id, command, key):
    row = input_by_key(db, scope_id, command, key)
    if not row:
        raise Rejected(404, "not_found", "找不到此输入的收据。")
    return _input_receipt(row)


def add_input(db, scope_id, root_id, body, key, *, admission_open):
    from json import dumps

    digest = sha256(
        dumps(
            [root_id, body.model_dump(mode="json")], ensure_ascii=False, sort_keys=True
        ).encode()
    ).digest()
    key_hash = sha256(key.encode("ascii")).digest()
    db.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('instance-input:' || %s::text || ':' || %s,0))",
        (scope_id, key),
    )
    saved = input_by_key(db, scope_id, body.command, key)
    if saved:
        if digest != saved[-1]:
            raise Rejected(409, "idempotency_conflict", "消息键已用于其他任务输入。")
        return _input_receipt(saved)
    if isinstance(body, QuestionGuideInput):
        from app.tasks.control import lock_question

        _, epoch, instance = lock_question(db, scope_id, root_id, body)
        if not instance or epoch != int(body.stop_epoch):
            raise Rejected(409, "stale_action", "原问题目前无法接收追加指令。")
    else:
        row = _current(db, scope_id, root_id, body)
        if row["root_state"] not in ("active", "waiting") or (
            body.command == "guide" and row["root_state"] != "active"
        ):
            raise Rejected(409, "stale_action", "原任务目前无法接收此类输入。")
    if body.command == "follow_up":
        if row["entry_mode"] == "once":
            raise Rejected(409, "conversation_mismatch", "单次执行请另开后续问题。")
        if not admission_open:
            raise Rejected(409, "admission_closed", "任务准入已关闭，请联系部署方。")
        _available(db, scope_id, row)
        if db.execute(
            _INPUT + " AND root_id=%s AND kind='follow_up' AND state='queued'",
            (scope_id, root_id),
        ).fetchone():
            raise Rejected(409, "follow_up_pending", "此任务已有排队追问。")
    else:
        count = db.execute(
            "SELECT count(*) FROM instance_input WHERE (scope_id,root_id)=(%s,%s) AND state='queued' AND kind='guide'",
            (scope_id, root_id),
        ).fetchone()[0]
        if count >= 8:
            raise Rejected(409, "guide_limit", "等待处理的引导已达上限。")
    result = db.execute(
        """INSERT INTO instance_input(scope_id,root_id,task_id,revision_no,attempt_no,stop_epoch,kind,message,key_hash,input_hash)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           RETURNING input_id,root_id,kind,message,state,child_root_id,input_hash""",
        (
            scope_id,
            root_id,
            int(body.task_id),
            body.revision_no,
            body.attempt_no,
            int(body.stop_epoch),
            body.command,
            body.message,
            key_hash,
            digest,
        ),
    ).fetchone()
    return _input_receipt(result)


def inputs(db, scope_id, root_ids):
    mapped = {}
    for row in db.execute(
        _INPUT + " AND root_id=ANY(%s) ORDER BY input_id", (scope_id, root_ids)
    ):
        mapped.setdefault(row[1], []).append(_input_receipt(row))
    return mapped


def attempts_for(db, scope_id, roots):
    grouped = {}
    attempts = db.execute(
        """SELECT t.root_id,t.task_id,a.attempt_no,t.revision_no,
           CASE WHEN t.attempt_no=a.attempt_no THEN t.state ELSE coalesce((SELECT substring(e.kind,6) FROM event e
             WHERE (e.scope_id,e.task_id,e.attempt_no)=(a.scope_id,a.task_id,a.attempt_no)
             AND e.kind IN ('task.done','task.failed','task.cancelled') ORDER BY e.event_id DESC LIMIT 1),'failed') END
           FROM task t JOIN attempt a USING(scope_id,task_id)
           WHERE t.scope_id=%s AND t.root_id=ANY(%s)
             AND t.task_id=(SELECT min(b.task_id) FROM task b WHERE
                 (b.scope_id,b.root_id,b.revision_no)=(t.scope_id,t.root_id,t.revision_no))
           ORDER BY t.revision_no,a.attempt_no""",
        (scope_id, roots),
    ).fetchall()
    for root, t, a, r, state in attempts:
        grouped.setdefault(root, []).append(
            AttemptState(task_id=str(t), attempt_no=a, revision_no=r, state=state)
        )
    return grouped


def snapshot_actions(
    db, scope_id, root_id, instance_id, task, revision, epoch, root_state, entry_mode
):
    if not instance_id:
        return [], [], 0
    remaining = retry_remaining(db, scope_id, root_id)
    history = attempts_for(db, scope_id, [root_id]).get(root_id, [])
    actions = []
    allowed = db.execute(
        "SELECT instance_target_kind(%s,%s,%s)",
        (scope_id, int(task.resource_id), task.version),
    ).fetchone()
    if allowed[0] not in ("native", "supervisor"):
        return actions, history, remaining
    args = {
        "task_id": task.task_id,
        "attempt_no": task.attempt_no,
        "revision_no": revision,
        "stop_epoch": str(epoch),
    }
    if root_state in ("active", "waiting"):
        actions.append(Revise(command="revise", **args))
        if root_state == "active":
            actions.append(Guide(command="guide", **args))
        if (
            allowed[0] == "native"
            and entry_mode != "once"
            and not db.execute(
                _INPUT + " AND root_id=%s AND kind='follow_up' AND state='queued'",
                (scope_id, root_id),
            ).fetchone()
        ):
            actions.append(FollowUp(command="follow_up", **args))
    elif (
        allowed[0] == "native"
        and root_state == "failed"
        and remaining
        and _retry_source(db, scope_id, int(task.task_id), task.attempt_no)
        and not busy(db, scope_id, instance_id)
    ):
        actions.append(Retry(command="retry", **args))
    return actions, history, remaining
