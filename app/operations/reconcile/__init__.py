"""Owner-visible verification details and local tracking controls."""

from app.identity import Rejected
from contracts.tasks import Verification


def details(row) -> Verification:
    root, operation, state, tracking, queryable, ref, marked, observed = row
    notice = {
        "sending": "仅登记了发送标记，是否发出未知。",
        "accepted": "对端已受理，最终结果尚未确认。",
        "unknown": "写入结果未知，查无记录也不能证明写入失败。",
        "succeeded": "对端已确认完成。",
        "failed": "对端已确认失败。",
        "remote_cancelled": "对端已确认取消。",
    }[state]
    if state in ("succeeded", "failed", "remote_cancelled"):
        next_step = "原操作已核实。"
    elif ref:
        next_step = "请将核实标识交给对端经办人，按原操作号核实。请勿重复提交。"
    else:
        next_step = "对端未提供原号查询或可转交的核实标识。请勿重复提交。"
    return Verification(
        root_id=str(root),
        operation_id=str(operation),
        observation=state,
        tracking=tracking,
        queryable=queryable,
        query_ref=str(ref) if ref else None,
        channel="original" if queryable else "none",
        notice=notice,
        marked_at=marked,
        observed_at=observed,
        responsible="对端经办人" if ref else "任务发起人",
        next_step=next_step,
    )


def pending(db, scope, *, root=None, conversation=None):
    rows = db.execute(
        """SELECT root_id,operation_id,observation,tracking,queryable,query_ref,marked_at,observed_at
           FROM pending_writes WHERE scope_id=%s AND (root_id=%s OR conversation_id=%s)
           ORDER BY operation_id""",
        (scope, root, conversation),
    )
    return [details(row) for row in rows]


def status(db, scope, root, operation, *, stop=False):
    args = (scope, root, operation)
    if stop:
        if db.execute("SELECT 1 FROM external_job WHERE (scope_id,root_id,operation_id)=(%s,%s,%s)", args).fetchone():
            raise Rejected(409, "job_managed", "请在作业卡片中停止该项跟踪。")
        db.execute("SELECT stop_operation_tracking(%s,%s,%s)", args)
    row = db.execute(
        """SELECT root_id,operation_id,observation,tracking,queryable,query_ref,marked_at,observed_at
           FROM operation_status WHERE (scope_id,root_id,operation_id)=(%s,%s,%s)""",
        args,
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到此操作，请检查任务和当前空间。")
    return details(row)


def task_records(db, scope, root):
    records = pending(db, scope, root=root)
    if not db.execute("SELECT to_regclass('mcp_trace') IS NOT NULL").fetchone()[0]:
        return records
    managed = {str(row[0]) for row in db.execute(
        """SELECT operation_id FROM external_job WHERE (scope_id,root_id)=(%s,%s)
           AND receipt_id IS NOT NULL""", (scope, root)
    )}
    rows = db.execute(
        """SELECT o.root_id,o.operation_id,o.observation,o.tracking,o.queryable,o.query_ref,o.marked_at,o.observed_at
           FROM operation_status o JOIN mcp_trace h USING(scope_id,root_id,operation_id)
           WHERE (o.scope_id,o.root_id)=(%s,%s) AND o.observation='succeeded'
             AND mcp_action_allowed(o.scope_id,o.root_id,o.operation_id,h.revision_no,'read')""",
        (scope, root),
    )
    return [record for record in records + [details(row) for row in rows] if record.operation_id not in managed]
