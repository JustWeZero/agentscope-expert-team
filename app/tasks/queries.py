from psycopg import Connection
from psycopg.rows import dict_row

from app.identity import Rejected
from contracts.tasks import (
    Activity,
    Blocked,
    Cancel,
    ContextUsage,
    Event,
    EventPage,
    HistoryTurn,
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
        "已达到本次任务的步数或执行时间上限。",
        "用户",
        "请缩小任务范围后再提问。",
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
      'delta',CASE WHEN e.kind='expert.intermediate' THEN o.body END,
      'previous_lease',e.lease_epoch<>t.lease_epoch)
      ORDER BY e.event_id) FILTER
      (WHERE e.kind IN ('expert.intermediate','tool.started','tool.finished','step.completed')
       AND b.available AND (t.state IN ('done','waiting','failed') OR
           (t.state='running' AND t.due>clock_timestamp())))
"""


def _details(db, scope, ids):
    if not ids:
        return {}
    rows = db.execute(
        """SELECT event_id,step_no,purpose,name,field_name,display_value,error,elapsed_ms
           FROM tool_activity WHERE scope_id=%s AND event_id=ANY(%s::bigint[])""",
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
            }
            if name
            else None,
        }
        for event_id, step, purpose, name, field, value, error, ms in rows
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
        for item in group:
            previous = item.pop("previous_lease")
            detail = details.get(item["event_id"])
            if detail is None and (previous or item["kind"] == "step.completed"):
                continue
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
) -> list[HistoryTurn]:
    """Read only preceding turns of this release, including terminal failures for display."""
    with db.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(
            f"""
            SELECT r.root_id,r.state,rev.message,rev.effort,o.body AS answer,
                   CASE WHEN %s THEN (
                       SELECT {_ACTIVITY} FROM event e
                       LEFT JOIN expert_output o USING(scope_id,task_id,attempt_no,event_id)
                       JOIN preset_release b ON (b.scope_id,b.resource_id,b.version)=
                          (t.scope_id,t.resource_id,t.version)
                       WHERE (e.scope_id,e.task_id,e.attempt_no)=
                          (t.scope_id,t.task_id,t.attempt_no)
                          AND e.lease_epoch<=t.lease_epoch) END AS activity,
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
            LEFT JOIN expert_output o ON (o.scope_id,o.task_id,o.attempt_no,o.event_id)=
                (e.scope_id,e.task_id,e.attempt_no,e.event_id)
            WHERE r.scope_id=%s AND r.conversation_id=%s AND r.root_id<%s
              AND t.resource_id=%s AND t.version=%s AND r.root_id>%s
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
            ),
        ).fetchall()
    if include_reasoning:
        _activities(db, s, rows)
    return [
        HistoryTurn(
            activity=row["activity"] or [],
            root_id=str(row["root_id"]),
            state=row["state"],
            message=row["message"],
            answer=row["answer"],
            reasoning=row["reasoning"],
            effort=row["effort"],
            stats=_stats(row),
        )
        for row in rows
    ]


def context_usage(db, scope, conversation, root, limit):
    used, total, partial, compressed, working = db.execute(
        """SELECT CASE WHEN count(*) FILTER(WHERE answer IS NOT FALSE)=0 THEN 0
                  ELSE (array_agg(CASE WHEN answer THEN tokens END ORDER BY root_id DESC)
                        FILTER (WHERE answer IS NOT FALSE))[1] END,
                  sum(tokens)::bigint, coalesce(bool_or(missing),false),
                  count(DISTINCT root_id) FILTER (WHERE compressed), coalesce(bool_or(compressing),false)
           FROM context_calls WHERE scope_id=%s AND conversation_id=%s AND root_id<=%s""",
        (scope, conversation, root),
    ).fetchone()
    return ContextUsage(
        limit=limit,
        used=used,
        cumulative=total if partial else total or 0,
        partial=partial,
        compressions=compressed,
        compressing=working,
    )


def snapshot(db: Connection, s: int, root_id: int) -> Snapshot:
    # Read new event attributes only on the corresponding rows. A restored
    # pre-0014 database can still reopen its original conversations.
    with db.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            f"""
            SELECT r.conversation_id, r.revision_no, r.stop_epoch, r.state, rev.message, rev.effort, cap.context_limit,
                   usage.elapsed_ms, usage.input_tokens, usage.output_tokens,
                   t.task_id, t.attempt_no, t.state AS task_state, t.resource_id, t.version,
                   v.binding_ref, v.revoked_at, output.answer, output.progress, output.reasoning, output.failure,
                   output.activity, output.budget,
                   (SELECT coalesce(max(e.event_id),0)
                      FROM task a JOIN event e USING (scope_id,task_id)
                      WHERE a.scope_id=r.scope_id AND a.root_id=r.root_id) AS cursor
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
                       AND t.state='running' AND t.due>clock_timestamp()) AS progress,
                    max(o.failure) FILTER (WHERE e.kind='task.failed' AND t.state='failed') AS failure,
                    {_ACTIVITY} AS activity,
                    (jsonb_agg(jsonb_build_object(
                      'step_no',to_jsonb(e)->'step_no',
                      'remaining_steps',to_jsonb(e)->'remaining_steps',
                      'remaining_ms',to_jsonb(e)->'remaining_ms')) FILTER
                      (WHERE e.kind='task.failed' AND t.state='failed'
                       AND o.failure='budget_exhausted'))->0 AS budget
                FROM event e LEFT JOIN expert_output o USING(scope_id,task_id,attempt_no,event_id)
                WHERE (e.scope_id,e.task_id,e.attempt_no)=
                      (t.scope_id,t.task_id,t.attempt_no)
                  AND (e.lease_epoch=t.lease_epoch OR (e.lease_epoch<t.lease_epoch
                       AND e.kind IN ('step.completed','expert.intermediate','tool.started','tool.finished')))
            ) output ON true
            WHERE r.scope_id=%s AND r.root_id=%s
            FOR SHARE OF c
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
        context=context_usage(
            db, s, row["conversation_id"], root_id, row["context_limit"]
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
            SELECT scope_id,root_id FROM root_task
            JOIN conversation USING(scope_id,conversation_id)
            WHERE scope_id=%s AND root_id=%s
        ), history AS NOT MATERIALIZED (
            SELECT e.*, CASE WHEN e.kind IN ('expert.delta','expert.reasoning','expert.intermediate')
                AND t.state='running' AND e.attempt_no=t.attempt_no
                AND e.lease_epoch=t.lease_epoch AND t.due>clock_timestamp() AND b.available
                THEN o.body END AS delta,
                CASE WHEN e.kind IN ('expert.intermediate','tool.started','tool.finished')
                AND t.state='running' AND e.attempt_no=t.attempt_no
                AND e.lease_epoch=t.lease_epoch AND t.due>clock_timestamp() AND b.available
                THEN e.step_no END AS active_step
            FROM target JOIN task t USING (scope_id,root_id)
            JOIN event e USING (scope_id,task_id)
            LEFT JOIN expert_output o ON (o.scope_id,o.task_id,o.attempt_no,o.event_id)=
               (e.scope_id,e.task_id,e.attempt_no,e.event_id)
            LEFT JOIN preset_release b ON (b.scope_id,b.resource_id,b.version)=
               (t.scope_id,t.resource_id,t.version)
        )
        SELECT (SELECT coalesce(max(event_id),0) FROM history),
               (%s=0 OR EXISTS (SELECT FROM history WHERE event_id=%s)),
               page.event_id,page.task_id,page.attempt_no,page.kind,page.occurred_at,page.delta,page.active_step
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
    details = _details(
        db,
        s,
        [
            event_id
            for _, _, event_id, _, _, kind, _, _, _ in rows[:limit]
            if kind in ("step.completed", "tool.started", "tool.finished")
        ],
    )
    page = [
        Event(
            event_id=str(event_id),
            task_id=str(task_id),
            attempt_no=attempt,
            kind=kind,
            occurred_at=at,
            delta=delta,
            **details.get(str(event_id), {"step_no": step_no}),
        )
        for _, _, event_id, task_id, attempt, kind, at, delta, step_no in rows[:limit]
        if event_id is not None
    ]
    return EventPage(
        root_id=str(root_id),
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
           SELECT r.conversation_id,r.root_id,r.state,coalesce(recent.title,left(rev.message,80)),a.name
           FROM recent JOIN root_task r USING(scope_id,conversation_id,root_id)
           JOIN task t USING(scope_id,root_id,revision_no)
           JOIN resource a USING(scope_id,resource_id)
           JOIN root_task first_turn ON (first_turn.scope_id,first_turn.root_id)=
               (r.scope_id,recent.first_root)
           JOIN revision rev ON (rev.scope_id,rev.root_id,rev.revision_no)=
               (first_turn.scope_id,first_turn.root_id,first_turn.revision_no)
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
