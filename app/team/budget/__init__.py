"""Frozen goal quotas and per-attempt clocks used by the coordinator and scheduler."""

from collections import Counter
from collections.abc import Sequence

from app.identity import Rejected
from contracts.agents import TeamBudget

_FIELDS = tuple(TeamBudget.model_fields)
_LIMITS = ",".join(_FIELDS)
STOP_REASONS = {"queue", "attempt_active", "goal_active"}


def freeze(db, sid: int, root: int, budget: TeamBudget):
    limits = tuple(getattr(budget, name) for name in _FIELDS)
    db.execute(
        f"INSERT INTO team_budget(scope_id,root_id,{_LIMITS}) VALUES (%s,%s,{','.join(['%s'] * len(limits))}) ON CONFLICT DO NOTHING",
        (sid, root, *limits),
    )
    if _limits(db, sid, root) != budget:
        raise Rejected(409, "frozen_budget", "该目标的预算已固定。")


def _limits(db, sid, root):
    row = db.execute(
        f"SELECT {_LIMITS} FROM team_budget WHERE (scope_id,root_id)=(%s,%s)",
        (sid, root),
    ).fetchone()
    return TeamBudget(**dict(zip(_FIELDS, row, strict=True))) if row else None


def _lock_goal(db, sid, root, revision):
    if not db.execute(
        "SELECT 1 FROM root_task WHERE (scope_id,root_id,revision_no)=(%s,%s,%s) AND state='active' FOR UPDATE",
        (sid, root, revision),
    ).fetchone():
        raise Rejected(409, "stale_action", "目标已关闭或修改，请刷新。")
    limits = _limits(db, sid, root)
    if limits is None:
        raise Rejected(409, "budget_missing", "该目标没有已固定的预算。")
    return limits


def validate_delegations(
    db, sid: int, root: int, revision: int, proposals: Sequence[tuple[int, int, int]]
):
    limits = _lock_goal(db, sid, root, revision)
    depths = dict(
        db.execute(
            """WITH RECURSIVE tree(task_id,depth) AS (
        SELECT t.task_id,0 FROM task t WHERE (t.scope_id,t.root_id,t.revision_no)=(%s,%s,%s)
          AND NOT EXISTS(SELECT FROM task_edge e WHERE (e.scope_id,e.target_id,e.kind)=(t.scope_id,t.task_id,'delegate'))
        UNION ALL
        SELECT e.target_id,p.depth+1 FROM tree p JOIN task_edge e ON e.source_id=p.task_id
        WHERE (e.scope_id,e.root_id,e.revision_no,e.kind)=(%s,%s,%s,'delegate')
    ) SELECT task_id,depth FROM tree""",
            (sid, root, revision, sid, root, revision),
        )
    )
    added = Counter()
    for parent, resource, _ in proposals:
        if parent not in depths:
            raise Rejected(409, "invalid_parent", "委派父任务必须属于同一目标及修订。")
        if depths[parent] + 1 > limits.depth:
            raise Rejected(409, "delegation_depth", "委派已达到目标深度额度。")
        added[resource] += 1
    used = dict(
        db.execute(
            """SELECT t.resource_id,count(*) FROM task_edge e JOIN task t
        ON (t.scope_id,t.task_id)=(e.scope_id,e.target_id)
        WHERE (e.scope_id,e.root_id,e.kind)=(%s,%s,'delegate')
        GROUP BY t.resource_id""",
            (sid, root),
        )
    )
    if any(
        used.get(resource, 0) + count > limits.per_expert
        for resource, count in added.items()
    ):
        raise Rejected(409, "expert_quota", "该专家在此目标里已达到委派额度。")


def _empty_decisions(db, sid, root, revision, number):
    return db.execute(
        """SELECT coalesce(max(decision_no),0)-coalesce(max(decision_no) FILTER (WHERE meaningful),0)
        FROM team_decision_budget WHERE (scope_id,root_id,revision_no)=(%s,%s,%s) AND decision_no<=%s""",
        (sid, root, revision, number),
    ).fetchone()[0]


def record_decision(
    db, sid: int, root: int, revision: int, number: int, *, meaningful: bool
):
    _lock_goal(db, sid, root, revision)
    if number <= 0:
        raise Rejected(409, "decision_order", "决策序号无效。")
    prior = db.execute(
        """SELECT meaningful FROM team_decision_budget
        WHERE (scope_id,root_id,revision_no,decision_no)=(%s,%s,%s,%s)""",
        (sid, root, revision, number),
    ).fetchone()
    if prior:
        if prior[0] != meaningful:
            raise Rejected(409, "decision_conflict", "该决策已登记其他结果。")
    else:
        if _empty_decisions(db, sid, root, revision, number - 1) >= 3:
            raise Rejected(409, "decision_exhausted", "已连续三次没有可执行的决策。")
        high = db.execute(
            """SELECT coalesce(max(decision_no),0) FROM team_decision_budget
            WHERE (scope_id,root_id,revision_no)=(%s,%s,%s)""",
            (sid, root, revision),
        ).fetchone()[0]
        if number != high + 1:
            raise Rejected(409, "decision_order", "请按顺序登记决策结果。")
        db.execute(
            "INSERT INTO team_decision_budget VALUES(%s,%s,%s,%s,%s)",
            (sid, root, revision, number, meaningful),
        )
    empty = _empty_decisions(db, sid, root, revision, number)
    return {"consecutive_empty": empty, "exhausted": empty >= 3}


def clock_status(db, sid, task):
    return db.execute("SELECT * FROM team_clock_status(%s,%s)", (sid, task)).fetchone()


def active_limit(db, sid, root):
    row = db.execute(
        "SELECT active_seconds*1000 FROM team_budget WHERE (scope_id,root_id)=(%s,%s)",
        (sid, root),
    ).fetchone()
    return row[0] if row else None


def pause_dependency(db, sid, task):
    """Classify an already parked dependency before committing its state change."""
    db.execute("SELECT team_pause_dependency(%s,%s)", (sid, task))


def expire(db, sid, task):
    return db.execute("SELECT team_expire(%s,%s)", (sid, task)).fetchone()[0]


def snapshot(db, sid, root):
    limits = _limits(db, sid, root)
    if limits is None:
        return None
    totals, *attempts = db.execute(
        "SELECT * FROM team_clock_read(%s,%s)", (sid, root)
    ).fetchall()
    _, _, queue, active, user, external = totals
    stops = db.execute(
        """SELECT task_id,attempt_no,reason,step_no,stopped_at FROM team_budget_stop
        WHERE (scope_id,root_id)=(%s,%s) ORDER BY stopped_at,task_id""",
        (sid, root),
    ).fetchall()
    return {
        "limits": limits.model_dump(),
        "elapsed": {
            "queue_ms": queue,
            "active_ms": active,
            "user_ms": user,
            "external_ms": external,
        },
        "active_remaining_ms": max(0, limits.active_seconds * 1000 - active),
        "attempts": [
            {
                "task_id": str(task),
                "attempt_no": n,
                "queue_ms": q,
                "active_ms": a,
                "user_ms": u,
                "external_ms": e,
                "attempt_remaining_ms": max(0, limits.attempt_seconds * 1000 - a),
                "retries_remaining": max(0, limits.retries - n + 1),
            }
            for task, n, q, a, u, e in attempts
        ],
        "stops": [
            {
                "task_id": str(task),
                "attempt_no": n,
                "reason": reason,
                "step_no": step,
                "stopped_at": when,
            }
            for task, n, reason, step, when in stops
        ],
    }
