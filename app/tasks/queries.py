from psycopg import Connection
from psycopg.rows import dict_row

from app.identity import Rejected
from app.instances import control as instance_control
from app.operations.reconcile import pending, task_records
from app.team import budget as team_budget
from contracts.tasks import (
    Activity,
    Blocked,
    Cancel,
    ContextUsage,
    Conversation,
    ConversationEvent,
    ConversationPage,
    DeliveredFile,
    Event,
    EventPage,
    HistoryTurn,
    InboxQuestion,
    Question,
    Snapshot,
    Task,
    TurnStats,
)

ISSUES = {
    "context_full": (
        "可用上下文不足，原文已保留。",
        "用户",
        "请缩小查询范围、缩短消息或新建对话。",
    ),
    "summary_failed": (
        "上下文压缩未完成，原文已保留。",
        "部署方",
        "请检查模型服务或新建对话。",
    ),
    "model_unknown": (
        "请求可能已发出，结果尚未确认。",
        "部署方",
        "请核对模型请求记录，避免重复发送。",
    ),
    "model_incomplete": (
        "模型响应不完整。",
        "部署方",
        "请检查模型服务的响应和结束标记。",
    ),
    "model_unavailable": (
        "固定模型连接不可用。",
        "预置资源管理员",
        "请检查连接配置和凭据版本。",
    ),
    "storage_unavailable": (
        "结果存储不可用。",
        "部署方",
        "请检查对象存储和已保存的步骤。",
    ),
    "sandbox_unavailable": ("隔离环境不可用。", "部署方", "请检查执行池状态。"),
    "invalid_candidate": ("专家输出未通过校验。", "部署方", "请核对模型和执行记录。"),
    "tool_denied": (
        "工具请求已拒绝。",
        "预置资源管理员",
        "请检查发布版本、目标限制和查询权限。",
    ),
    "tool_unknown": (
        "工具查询结果尚未确认，已停止续答。",
        "部署方",
        "请核对执行记录，避免重复查询。",
    ),
    "budget_exhausted": (
        "任务已停止，请检查排队记录和主管决策。",
        "用户",
        "请检查执行资源或补充明确的派工要求。",
    ),
    "authorization_changed": (
        "模型授权已变化。",
        "预置资源管理员",
        "请检查专家与模型版本授权。",
    ),
}


def _stats(row: dict) -> TurnStats | None:
    if row["elapsed_ms"] is None:
        return None
    return TurnStats(
        elapsed_ms=row["elapsed_ms"],
        input_tokens=row["input_tokens"],
        output_tokens=row["output_tokens"],
    )


# The model history path never loads display values. Resolve all visible
# activity in a single batch per page, not once per event or historical turn.
_ACTIVITY = """
    jsonb_agg(jsonb_build_object(
      'event_id',e.event_id::text,'kind',e.kind,'step_no',to_jsonb(e)->'step_no',
      'task_id',e.task_id::text,'attempt_no',e.attempt_no,
      'call_path',to_jsonb(e)->'call_path','call_ref',to_jsonb(e)->'call_alias',
      'ordinal',to_jsonb(e)->'ordinal','wait_version',to_jsonb(e)->'wait_version',
      'delta',CASE WHEN e.kind='expert.intermediate' THEN o.body
                   WHEN e.kind='tool.delta' THEN '已完成查询，正在核对结果。' END,
      'previous_lease',e.lease_epoch<>t.lease_epoch)
      ORDER BY e.event_id) FILTER
      (WHERE (e.kind IN ('question.waiting','question.resumed') AND t.state<>'cancelled') OR
       e.kind IN ('expert.intermediate','tool.started','tool.delta','tool.finished','step.completed')
       AND b.available AND (t.state IN ('done','waiting','failed') OR
           (t.state='running' AND t.due>clock_timestamp())))
"""


def _details(db, scope, ids):
    if not ids:
        return {}
    rows = db.execute(
        """SELECT d.event_id,coalesce(a.step_no,d.step_no),a.purpose,coalesce(z.name,a.name),
                  a.field_name,a.display_value,a.error,
                  CASE WHEN d.kind='tool.finished' THEN coalesce(z.elapsed_ms,a.elapsed_ms) END,
                  CASE WHEN d.kind='tool.finished' THEN z.projection END
           FROM event d LEFT JOIN event started ON d.kind='tool.delta' AND started.kind='tool.started'
             AND (d.scope_id,d.task_id,d.call_id)=(started.scope_id,started.task_id,started.call_id)
           LEFT JOIN tool_activity a ON (a.scope_id,a.event_id)=(d.scope_id,coalesce(started.event_id,d.event_id))
           LEFT JOIN result_activity z ON d.kind IN ('tool.started','tool.delta','tool.finished')
              AND (z.scope_id,z.task_id,z.call_id)=(d.scope_id,d.task_id,d.call_id)
           WHERE d.scope_id=%s AND d.event_id=ANY(%s::bigint[])
             AND (a.event_id IS NOT NULL OR z.call_id IS NOT NULL)""",
        (scope, ids),
    )
    return {
        str(event_id): {
            "step_no": step,
            "purpose": purpose,
            "tool": {
                "name": name,
                "field": field,
                "value": value,
                "error": error,
                "elapsed_ms": ms,
                **(projection or {}),
            }
            if name
            else None,
        }
        for event_id, step, purpose, name, field, value, error, ms, projection in rows
    }


def _activities(db, scope, rows):
    groups = [r["activity"] or [] for r in rows]
    # A pre-tool release can still have model checkpoints (including 0012
    # backups). These must not create a tool timeline or need the new view.
    for group in groups:
        if all(a["kind"] == "step.completed" for a in group):
            group.clear()
    details = _details(db, scope, [int(a["event_id"]) for g in groups for a in g])
    for row, group in zip(rows, groups):
        row["activity"] = []
        finished = {
            item["call_ref"] for item in group if item["kind"] == "tool.finished"
        }
        for item in group:
            if item["kind"] == "tool.delta" and item["call_ref"] in finished:
                continue
            previous = item.pop("previous_lease")
            detail = details.get(item["event_id"])
            if detail is None and (previous or item["kind"] == "step.completed"):
                continue
            if item["ordinal"] is not None:
                item["call_no"] = item["ordinal"] + 1
            row["activity"].append(Activity.model_validate(item | (detail or {})))


def prior_turns(
    db: Connection,
    s: int,
    conversation_id: int,
    root_id: int,
    resource_id: int,
    version: int,
    after: int = 0,
    *,
    include_reasoning: bool = False,
    instance_id: int | None = None,
) -> list[HistoryTurn]:
    """Read only preceding turns of this release, including terminal failures for display."""
    with db.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(
            f"""
            SELECT r.root_id,r.state,r.revision_no,to_jsonb(r)->>'instance_id' AS instance_id,rev.message,rev.effort,o.body AS answer,
                   CASE WHEN %s THEN (
                       SELECT {_ACTIVITY} FROM event e
                       LEFT JOIN LATERAL (
                           SELECT body FROM expert_output WHERE e.kind='expert.intermediate'
                             AND (scope_id,task_id,attempt_no,event_id)=
                                 (e.scope_id,e.task_id,e.attempt_no,e.event_id)
                           OFFSET 0
                       ) o ON true
                       JOIN preset_release b ON (b.scope_id,b.resource_id,b.version)=
                          (t.scope_id,t.resource_id,t.version)
                       WHERE (e.scope_id,e.task_id,e.attempt_no)=
                          (t.scope_id,t.task_id,t.attempt_no)
                          AND (e.lease_epoch<=t.lease_epoch OR
                               e.kind IN ('question.waiting','question.resumed'))) END AS activity,
                   CASE WHEN %s AND o.body IS NOT NULL AND EXISTS (
                     SELECT FROM preset_release b WHERE
                       (b.scope_id,b.resource_id,b.version)=(t.scope_id,t.resource_id,t.version)
                       AND b.available)
                   THEN (SELECT string_agg(p.body,'' ORDER BY x.event_id)
                         FROM event x JOIN expert_output p USING(scope_id,task_id,attempt_no,event_id)
                         WHERE (x.scope_id,x.task_id,x.attempt_no,x.lease_epoch)=
                               (t.scope_id,t.task_id,t.attempt_no,t.lease_epoch)
                           AND x.kind='expert.reasoning') END AS reasoning,
                   usage.elapsed_ms,usage.input_tokens,usage.output_tokens
            FROM root_task r
            JOIN revision rev USING(scope_id,root_id,revision_no)
            JOIN task t USING(scope_id,root_id,revision_no)
            LEFT JOIN turn_stats usage USING(scope_id,task_id)
            LEFT JOIN event e ON (e.scope_id,e.task_id,e.attempt_no,e.lease_epoch)=
                (t.scope_id,t.task_id,t.attempt_no,t.lease_epoch)
                AND e.kind='task.done' AND r.state='done' AND t.state='done'
            LEFT JOIN LATERAL (
                SELECT body FROM expert_output WHERE (scope_id,task_id,attempt_no,event_id)=
                    (e.scope_id,e.task_id,e.attempt_no,e.event_id) OFFSET 0
            ) o ON true
            WHERE r.scope_id=%s AND r.conversation_id=%s AND r.root_id<%s
              AND t.task_id=(SELECT min(a.task_id) FROM task a WHERE
                   (a.scope_id,a.root_id,a.revision_no)=(r.scope_id,r.root_id,r.revision_no))
              AND t.resource_id=%s AND t.version=%s AND r.root_id>%s
              AND (%s::bigint IS NULL OR (to_jsonb(r)->>'instance_id')::bigint=%s)
            ORDER BY r.root_id
            """,
            (
                include_reasoning,
                include_reasoning,
                s,
                conversation_id,
                root_id,
                resource_id,
                version,
                after,
                instance_id,
                instance_id,
            ),
        ).fetchall()
    inputs, attempts = {}, {}
    if include_reasoning:
        _activities(db, s, rows)
        managed_roots = [row["root_id"] for row in rows if row["instance_id"]]
        if managed_roots:
            inputs = instance_control.inputs(db, s, managed_roots)
            attempts = instance_control.attempts_for(db, s, managed_roots)
    from app.team.delivery import read

    deliveries = read(db, s, [row["root_id"] for row in rows])
    return [
        HistoryTurn(
            failed=row["state"] == "failed",
            partial=row["state"] == "partial",
            **deliveries.get(row["root_id"], {}),
            activity=row["activity"] or [],
            root_id=str(row["root_id"]),
            state=row["state"],
            message=row["message"],
            answer=row["answer"]
            if row["root_id"] not in deliveries
            or deliveries[row["root_id"]]["final_result_ref"]
            else None,
            reasoning=row["reasoning"],
            effort=row["effort"],
            stats=_stats(row),
            instance_id=row["instance_id"],
            revision_no=row["revision_no"],
            inputs=inputs.get(row["root_id"], []),
            attempts=attempts.get(row["root_id"], []),
        )
        for row in rows
    ]


def context_usage(db, scope, conversation, root, limit, instance_id=None):
    used, total, partial, compressed, working = db.execute(
        """SELECT CASE WHEN count(*) FILTER(WHERE answer IS NOT FALSE)=0 THEN 0
                  ELSE (array_agg(CASE WHEN answer THEN tokens END ORDER BY root_id DESC)
                        FILTER (WHERE answer IS NOT FALSE))[1] END,
                  sum(tokens)::bigint, coalesce(bool_or(missing),false),
                  count(DISTINCT root_id) FILTER (WHERE compressed), coalesce(bool_or(compressing),false)
           FROM context_calls calls WHERE scope_id=%s AND conversation_id=%s AND root_id<=%s
             AND (%s::bigint IS NULL OR EXISTS (SELECT FROM root_task r
                WHERE (r.scope_id,r.root_id)=(calls.scope_id,calls.root_id)
                  AND (to_jsonb(r)->>'instance_id')::bigint=%s))""",
        (scope, conversation, root, instance_id, instance_id),
    ).fetchone()
    return ContextUsage(
        limit=limit,
        used=used,
        cumulative=total if partial else total or 0,
        partial=partial,
        compressions=compressed,
        compressing=working,
    )


def _attach_files(db, scope, turns):
    if not db.execute("SELECT to_regclass('work_file')").fetchone()[0]:
        return
    by_root = {int(turn.root_id): turn for turn in turns}
    rows = db.execute(
        """SELECT r.root_id, f.file_id, v.version, f.name
           FROM root_task r
           LEFT JOIN revision_input_source src USING(scope_id,root_id,revision_no)
           JOIN work_file f USING(scope_id,root_id)
           JOIN work_version v USING(scope_id,root_id,file_id)
           WHERE r.scope_id=%s AND r.root_id=ANY(%s)
             AND f.revision_no=coalesce(src.source_revision,r.revision_no)
             AND v.from_input
           ORDER BY r.root_id,f.file_id""",
        (scope, list(by_root)),
    )
    for root, file_id, version, name in rows:
        by_root[root].attachments.append(
            DeliveredFile(file_id=str(file_id), version=version, name=name)
        )


def snapshot(db: Connection, s: int, root_id: int, *, whole=False) -> Snapshot:
    # Read new event attributes only on the corresponding rows. A restored
    # pre-0014 database can still reopen its original conversations.
    with db.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            f"""
            SELECT r.conversation_id, r.revision_no, r.stop_epoch, r.state, rev.message, rev.effort, cap.context_limit,
                   coalesce(to_jsonb(c)->>'entry_mode','chat') AS entry_mode,
                   usage.elapsed_ms, usage.input_tokens, usage.output_tokens,
                   t.task_id, t.attempt_no, t.state AS task_state, t.resource_id, t.version,
                   to_jsonb(r)->>'instance_id' AS instance_id,b.available AS bound_available,
                   v.binding_ref, v.revoked_at, output.answer, output.progress, output.reasoning, output.failure,
                   output.activity, output.budget, output.tool_waiting,
                   to_regclass('pending_writes') IS NOT NULL AS managed,
                   (SELECT coalesce(max(e.event_id),0)
                      FROM task a JOIN root_task h USING(scope_id,root_id)
                      JOIN event e USING (scope_id,task_id)
                      WHERE a.scope_id=r.scope_id AND {"h.conversation_id=r.conversation_id" if whole else "a.root_id=r.root_id"}) AS cursor
            FROM root_task r
            JOIN conversation c USING (scope_id,conversation_id)
            JOIN revision rev USING (scope_id,root_id,revision_no)
            JOIN task t USING (scope_id,root_id,revision_no)
            JOIN resource_version v USING (scope_id,resource_id,version)
            LEFT JOIN context_capacity cap USING(scope_id,resource_id,version)
            LEFT JOIN preset_release b USING(scope_id,resource_id,version)
            LEFT JOIN turn_stats usage USING(scope_id,task_id)
            LEFT JOIN LATERAL (
                SELECT max(o.body) FILTER (WHERE e.kind='task.done' AND t.state='done') AS answer,
                    string_agg(o.body,'' ORDER BY e.event_id) FILTER
                      (WHERE e.kind='expert.reasoning' AND b.available
                       AND (t.state='done' OR (t.state='running' AND t.due>clock_timestamp()))) AS reasoning,
                    string_agg(o.body,'' ORDER BY e.event_id) FILTER
                      (WHERE e.kind='expert.delta' AND b.available
                       AND t.state='running' AND t.due>clock_timestamp()
                       AND e.event_id>coalesce((
                           SELECT max(i.event_id) FROM event i
                           WHERE (i.scope_id,i.task_id,i.attempt_no,i.lease_epoch)=
                                 (t.scope_id,t.task_id,t.attempt_no,t.lease_epoch)
                             AND i.kind='expert.intermediate'
                       ),0)) AS progress,
                    max(o.failure) FILTER (WHERE e.kind='task.failed' AND t.state='failed') AS failure,
                    {_ACTIVITY} AS activity,
                    bool_or(e.kind='task.waiting' AND to_jsonb(e)->>'call_alias' IS NOT NULL) AS tool_waiting,
                    (jsonb_agg(jsonb_build_object(
                      'step_no',to_jsonb(e)->'step_no',
                      'remaining_steps',to_jsonb(e)->'remaining_steps',
                      'remaining_ms',to_jsonb(e)->'remaining_ms')) FILTER
                      (WHERE e.kind='task.failed' AND t.state='failed'
                       AND o.failure='budget_exhausted' AND e.step_no IS NOT NULL))->0 AS budget
                FROM event e
                -- Pin each permission check to the required event. Completed turns
                -- need the final answer, not every superseded streaming fragment.
                LEFT JOIN LATERAL (
                    SELECT body,failure FROM expert_output
                    WHERE (scope_id,task_id,attempt_no,event_id)=
                          (e.scope_id,e.task_id,e.attempt_no,e.event_id)
                      AND (e.kind IN ('task.done','task.failed','expert.intermediate','expert.reasoning')
                           OR (e.kind='expert.delta' AND t.state='running'))
                    OFFSET 0
                ) o ON true
                WHERE (e.scope_id,e.task_id,e.attempt_no)=
                      (t.scope_id,t.task_id,t.attempt_no)
                  AND (e.lease_epoch=t.lease_epoch OR e.kind IN ('question.waiting','question.resumed')
                       OR (e.kind='task.failed' AND e.lease_epoch IS NULL)
                       OR (e.lease_epoch<t.lease_epoch AND e.kind IN
                         ('step.completed','expert.intermediate','tool.started','tool.delta','tool.finished')))
            ) output ON true
            WHERE r.scope_id=%s AND r.root_id=%s
            ORDER BY t.task_id LIMIT 1 FOR SHARE OF c
            """,
            (s, root_id),
        ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到任务，请检查当前空间。")
    _activities(db, s, [row])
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
    if code := row["failure"]:
        reason, owner, next_step = ISSUES[code]
        blocked = Blocked(
            code=code, reason=reason, responsible=owner, next_step=next_step
        )
    if task.state == "waiting" and row["tool_waiting"]:
        blocked = Blocked(
            code="tool_waiting",
            reason="工具查询尚未返回，任务正在等待核实结果。",
            responsible="执行服务",
            next_step="请稍后刷新或取消任务，避免重复提交。",
        )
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
    instance_id = row["instance_id"]
    extra, attempts, remaining = instance_control.snapshot_actions(
        db,
        s,
        root_id,
        instance_id,
        task,
        row["revision_no"],
        row["stop_epoch"],
        row["state"],
        row["entry_mode"],
    )
    if any(action.command == "retry" for action in extra):
        blocked = Blocked(
            code="pre_send_unavailable",
            reason="连接暂时未建立，请求未发出。",
            responsible="部署方",
            next_step="可使用原版本、原输入安全重试。",
        )
    if (
        instance_id
        and row["state"] in ("active", "waiting", "failed")
        and row["bound_available"] is False
    ):
        blocked = Blocked(
            code="release_revoked",
            reason="固定的发布版或模型已停用。",
            responsible="预置资源管理员",
            next_step="请选择可用版本另开任务。",
        )
    from app.team.delivery import read

    delivery = (
        read(db, s, [root_id]).get(root_id, {})
        if row["state"] in ("partial", "done", "failed")
        else {}
    )
    if delivery and not delivery["final_result_ref"]:
        row["answer"] = None
    turn, later = db.execute(
        """SELECT count(*) FILTER (WHERE root_id<=%s), count(*) FILTER (WHERE root_id>%s)
           FROM root_task WHERE scope_id=%s AND conversation_id=%s""",
        (root_id, root_id, s, row["conversation_id"]),
    ).fetchone()
    result = Snapshot(
        turn_number=turn,
        later_turns=later,
        failed=row["state"] == "failed",
        partial=row["state"] == "partial",
        **delivery,
        mode=row["entry_mode"],
        context=context_usage(
            db,
            s,
            row["conversation_id"],
            root_id,
            row["context_limit"],
            instance_id,
        ),
        conversation_id=str(row["conversation_id"]),
        root_id=str(root_id),
        state=row["state"],
        message=row["message"],
        answer=row["answer"],
        reasoning=row["reasoning"],
        effort=row["effort"],
        stats=_stats(row),
        history=prior_turns(
            db,
            s,
            row["conversation_id"],
            root_id,
            row["resource_id"],
            row["version"],
            include_reasoning=True,
        ),
        progress=row["progress"],
        activity=row["activity"] or [],
        budget=row["budget"],
        team_budget=team_budget.snapshot(db, s, root_id),
        revision_no=row["revision_no"],
        stop_epoch=str(row["stop_epoch"]),
        task=task,
        cursor=str(row["cursor"]),
        blocked=blocked,
        allowed_actions=actions + extra,
        instance_id=instance_id,
        attempts=attempts,
        retry_remaining=remaining,
        inputs=instance_control.inputs(db, s, [root_id]).get(root_id, [])
        if instance_id
        else [],
        verification=task_records(db, s, root_id) if row["managed"] else [],
        questions=questions(db, s, root_id)
        if row["managed"] and row["state"] in ("active", "waiting")
        else [],
    )
    _attach_files(db, s, [*result.history, result])
    return result


def questions(db, s, root_id=None):
    rows = db.execute(
        """SELECT q.root_id::text,q.revision_no,q.task_id::text,q.attempt_no,
               q.question_id::text,q.wait_version,q.recipient_id::text,q.text,r.conversation_id::text,
               CASE WHEN EXISTS (SELECT FROM task_edge e
                   WHERE (e.scope_id,e.target_id,e.kind)=(t.scope_id,t.task_id,'delegate')) THEN b.name END
           FROM question q JOIN task t USING(scope_id,root_id,revision_no,task_id,attempt_no)
           JOIN root_task r USING(scope_id,root_id,revision_no,stop_epoch)
           JOIN resource_version v USING(scope_id,resource_id,version)
           LEFT JOIN preset_release b USING(scope_id,resource_id,version)
           WHERE q.scope_id=%s AND q.closed_at IS NULL
             AND (%s::bigint IS NULL OR q.root_id=%s)
             AND r.state IN ('waiting','active') AND t.state='waiting'
             AND v.revoked_at IS NULL AND b.available IS DISTINCT FROM false
           ORDER BY q.created_at,q.question_id""",
        (s, root_id, root_id),
    ).fetchall()
    model = InboxQuestion if root_id is None else Question
    return [
        model(
            root_id=root,
            revision_no=revision,
            task_id=task,
            attempt_no=attempt,
            question_id=qid,
            wait_version=wait,
            recipient_id=pid,
            expert=expert,
            text=text,
            **({"conversation_id": cid} if root_id is None else {}),
        )
        for root, revision, task, attempt, qid, wait, pid, text, cid, expert in rows
    ]


def conversation(db, s, cid):
    if not db.execute(
        "SELECT 1 FROM conversation WHERE scope_id=%s AND conversation_id=%s FOR SHARE",
        (s, cid),
    ).fetchone():
        raise Rejected(404, "not_found", "找不到会话，请检查当前空间。")
    root_id = db.execute(
        "SELECT max(root_id) FROM root_task WHERE scope_id=%s AND conversation_id=%s",
        (s, cid),
    ).fetchone()[0]
    if root_id is None:
        raise Rejected(404, "not_found", "找不到会话，请检查当前空间。")
    current = snapshot(db, s, root_id, whole=True)
    writes = pending(db, s, conversation=cid)
    return Conversation(
        **current.model_dump(),
        pending_count=len(writes),
        pending_operations=writes,
        verification_ids=[op.query_ref for op in writes if op.query_ref],
        deletion_notice="删除会话不会撤销远端操作。请先保存需要核实的标识。",
    )


def events(
    db: Connection, s: int, root_id: int, after: int, limit: int, *, conversation=False
):
    target = "conversation_id" if conversation else "root_id"
    previous = "previous_conversation" if conversation else "previous_root"
    rows = db.execute(
        f"""
        WITH target AS (
            SELECT scope_id,root_id FROM root_task
            JOIN conversation USING(scope_id,conversation_id)
            WHERE scope_id=%s AND {target}=%s
        ), history AS NOT MATERIALIZED (
            SELECT e.*,t.root_id,
                t.state='running' AND e.attempt_no=t.attempt_no
                AND e.lease_epoch=t.lease_epoch AND t.due>clock_timestamp() AND b.available AS current,
                o.body
            FROM target JOIN task t USING (scope_id,root_id)
            JOIN event e USING (scope_id,task_id)
            LEFT JOIN LATERAL (
                SELECT body FROM expert_output
                WHERE t.state='running' AND e.kind IN ('expert.delta','expert.reasoning','expert.intermediate')
                  AND (scope_id,task_id,attempt_no,event_id)=
                      (e.scope_id,e.task_id,e.attempt_no,e.event_id)
                OFFSET 0
            ) o ON true
            LEFT JOIN preset_release b ON (b.scope_id,b.resource_id,b.version)=
               (t.scope_id,t.resource_id,t.version)
        )
        SELECT (SELECT coalesce(max(event_id),0) FROM history),
               (%s=0 OR EXISTS (SELECT FROM history WHERE event_id=%s)),
               event_id,task_id,attempt_no,kind,occurred_at,
               CASE WHEN current AND kind IN ('expert.delta','expert.reasoning','expert.intermediate')
                    THEN body WHEN current AND kind='tool.delta' THEN '已完成查询，正在核对结果。' END,
               CASE WHEN current THEN step_no END,root_id,{previous},call_path,call_alias,ordinal,wait_version
        FROM (SELECT 1 WHERE EXISTS (SELECT FROM target)) visible
        LEFT JOIN (
            SELECT * FROM history WHERE event_id>%s ORDER BY event_id LIMIT %s
        ) page ON true ORDER BY page.event_id
        """,
        (s, root_id, after, after, after, limit + 1),
    ).fetchall()
    if not rows:
        raise Rejected(404, "not_found", "找不到任务，请检查当前空间。")
    watermark, valid = rows[0][:2]
    cursor = after
    for row in rows:
        if not valid or (row[2] is not None and row[10] != cursor):
            raise Rejected(409, "cursor_invalid", "事件游标已失效，请重新读取快照。")
        cursor = row[2]
    details = _details(
        db,
        s,
        [
            row[2]
            for row in rows[:limit]
            if row[5]
            in ("step.completed", "tool.started", "tool.delta", "tool.finished")
        ],
    )
    model = ConversationEvent if conversation else Event
    page = [
        model(
            event_id=str(event_id),
            task_id=str(task_id),
            attempt_no=attempt,
            kind=kind,
            occurred_at=at,
            delta=delta,
            call_path=path,
            call_ref=alias,
            ordinal=ordinal,
            call_no=ordinal + 1 if ordinal is not None else None,
            wait_version=wait,
            **({"root_id": str(rid)} if conversation else {}),
            **details.get(str(event_id), {"step_no": step_no}),
        )
        for _, _, event_id, task_id, attempt, kind, at, delta, step_no, rid, _, path, alias, ordinal, wait in rows[
            :limit
        ]
        if event_id is not None
    ]
    result = ConversationPage if conversation else EventPage
    return result(
        **{target: str(root_id)},
        events=page,
        cursor=page[-1].event_id if page else str(after),
        watermark=str(watermark),
        has_more=len(rows) > limit,
    )


def conversations(db: Connection, scope: int):
    experts = db.execute(
        """SELECT DISTINCT ON (resource_id) resource_id,name,version,context_limit
           FROM preset_release LEFT JOIN context_capacity USING(scope_id,resource_id,version)
           WHERE scope_id=%s AND available
           ORDER BY resource_id,version DESC""",
        (scope,),
    ).fetchall()
    recent = db.execute(
        """WITH recent AS (
               SELECT scope_id,conversation_id,title,min(root_id) AS first_root,max(root_id) AS root_id
               FROM root_task JOIN conversation USING(scope_id,conversation_id)
               WHERE scope_id=%s GROUP BY scope_id,conversation_id,title
               ORDER BY max(root_id) DESC LIMIT 40
           )
           SELECT r.conversation_id,r.root_id,r.state,coalesce(recent.title,left(rev.message,80)),
                  CASE WHEN coalesce(b.name,a.name) LIKE 'catalog/%%' THEN '已停用的智能体'
                       ELSE coalesce(b.name,a.name) END
           FROM recent JOIN root_task r USING(scope_id,conversation_id,root_id)
           JOIN task t USING(scope_id,root_id,revision_no)
           JOIN resource a USING(scope_id,resource_id)
           LEFT JOIN preset_release b USING(scope_id,resource_id,version)
           JOIN root_task first_turn ON (first_turn.scope_id,first_turn.root_id)=
               (r.scope_id,recent.first_root)
           JOIN revision rev ON (rev.scope_id,rev.root_id,rev.revision_no)=
               (first_turn.scope_id,first_turn.root_id,first_turn.revision_no)
           WHERE t.task_id=(SELECT min(a.task_id) FROM task a WHERE
                 (a.scope_id,a.root_id,a.revision_no)=(r.scope_id,r.root_id,r.revision_no))
           ORDER BY r.root_id DESC""",
        (scope,),
    ).fetchall()
    return {
        "experts": [
            {
                "resource_id": str(key),
                "name": name,
                "version": version,
                "context_limit": limit,
            }
            for key, name, version, limit in experts
        ],
        "recent": [
            {
                "conversation_id": str(conversation),
                "root_id": str(root),
                "state": state,
                "title": title,
                "expert": name,
            }
            for conversation, root, state, title, name in recent
        ],
    }
