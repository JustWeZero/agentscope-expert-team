"""Read a bounded event stream and construct a frame without live task state."""

from app.identity import Rejected
from app.tasks.queries import _details

AUTHORIZED = """
    SELECT t.scope_id,t.task_id,t.revision_no,p.name,t.resource_id,t.version,coalesce(i.instance_id,r.instance_id) AS instance_id
    FROM task t JOIN root_task r USING(scope_id,root_id)
    JOIN preset_release p USING(scope_id,resource_id,version)
    LEFT JOIN task_instance u USING(scope_id,task_id)
    LEFT JOIN chat_instance i ON (i.scope_id,i.instance_id,i.conversation_id,i.resource_id,i.version)=
        (u.scope_id,u.instance_id,r.conversation_id,t.resource_id,t.version)
    WHERE (t.scope_id,t.root_id)=(%(sid)s,%(root)s) AND p.available AND (u.instance_id IS NULL OR i.instance_id IS NOT NULL)
"""
EVENTS = f"""
    SELECT e.*,t.revision_no,t.name,t.resource_id,t.version,t.instance_id
    FROM event e JOIN ({AUTHORIZED}) t USING(scope_id,task_id)
"""
STATES = {
    "task.submitted": "ready",
    "task.transmitted": "ready",
    "task.claimed": "running",
    "task.started": "running",
    "task.waiting": "waiting",
    "question.waiting": "waiting",
    "question.resumed": "ready",
    "task.done": "done",
    "task.failed": "failed",
    "task.cancelled": "cancelled",
}


def _accessible(db, args):
    row = db.execute(
        """SELECT c.conversation_id,p.available FROM root_task r
        JOIN conversation c USING(scope_id,conversation_id)
        JOIN LATERAL (SELECT t.resource_id,t.version FROM task t
            WHERE (t.scope_id,t.root_id,t.revision_no)=(r.scope_id,r.root_id,r.revision_no)
            ORDER BY t.task_id LIMIT 1) anchor ON true
        LEFT JOIN preset_release p ON (p.scope_id,p.resource_id,p.version)=(r.scope_id,anchor.resource_id,anchor.version)
        WHERE (r.scope_id,r.root_id)=(%(sid)s,%(root)s) AND c.trial_id IS NULL""",
        args,
    ).fetchone()
    if not row or not row[1]:
        raise Rejected(
            404, "not_found", "找不到该任务的回放，请检查账号、空间与当前授权。"
        )
    return row[0]


def _cursor_error():
    return Rejected(409, "replay_cursor_invalid", "回放位置已失效，请重新打开回放。")


def _event_times(db, args, *events):
    requested = set(events) - {0}
    if not requested:
        return {}
    times = dict(
        db.execute(
            f"SELECT event_id,occurred_at FROM ({EVENTS}) history WHERE event_id=ANY(%(events)s)",
            args | {"events": list(requested)},
        )
    )
    if times.keys() != requested:
        raise _cursor_error()
    return times


def timeline(db, sid, root, upper, after, limit):
    args = {"sid": sid, "root": root, "after": after, "limit": limit + 1}
    cid = _accessible(db, args)
    # link_event serializes writers by conversation and advances IDs after waiting.
    # A later committed event cannot insert itself into an existing root prefix.
    if upper is None:
        upper = db.execute(
            f"SELECT coalesce(max(event_id),0) FROM ({EVENTS}) history", args
        ).fetchone()[0]
    if after > upper:
        raise _cursor_error()
    _event_times(db, args, upper, after)
    rows = db.execute(
        f"""SELECT event_id,previous_root,task_id,attempt_no,revision_no,kind,occurred_at,call_alias,step_no
        FROM ({EVENTS}) history WHERE event_id>%(after)s AND event_id<=%(upper)s ORDER BY event_id LIMIT %(limit)s""",
        args | {"upper": upper},
    ).fetchall()
    details = _details(
        db, sid, [e[0] for e in rows[:limit] if e[5].startswith("tool.")]
    )
    events = []
    cursor = after
    incomplete = False
    for event, previous, task, attempt, revision, kind, when, alias, step in rows[
        :limit
    ]:
        incomplete |= previous != cursor
        tool = details.get(str(event), {}).get("tool")
        events.append(
            {
                "id": str(event),
                "task_id": str(task),
                "attempt_no": attempt,
                "revision_no": revision,
                "kind": kind,
                "at": when,
                "call_id": alias,
                "step_no": step,
                "tool": tool["name"] if tool else None,
            }
        )
        cursor = event
    _accessible(db, args)
    return {
        "root_id": str(root),
        "conversation_id": str(cid),
        "upper": str(upper),
        "cursor": str(cursor),
        "has_more": len(rows) > limit,
        "incomplete": incomplete,
        "events": events,
    }


def _attempts(db, args):
    rows = db.execute(
        f"""WITH history AS MATERIALIZED ({EVENTS} WHERE e.event_id<=%(at)s),
        occurred AS (SELECT DISTINCT ON (task_id,attempt_no) task_id,attempt_no,revision_no,name,resource_id,instance_id,version
            FROM history ORDER BY task_id,attempt_no,event_id),
        status AS (SELECT DISTINCT ON (task_id,attempt_no) task_id,attempt_no,kind
            FROM history WHERE kind=ANY(%(states)s)
            ORDER BY task_id,attempt_no,event_id DESC)
        SELECT o.task_id,o.attempt_no,o.revision_no,o.name,o.resource_id,o.instance_id,o.version,s.kind,v.message
        FROM occurred o LEFT JOIN status s USING(task_id,attempt_no)
        JOIN revision v ON (v.scope_id,v.root_id,v.revision_no)=(%(sid)s,%(root)s,o.revision_no)
        ORDER BY o.revision_no,o.task_id,o.attempt_no""",
        args | {"states": list(STATES)},
    ).fetchall()
    return [
        {
            "task_id": str(t),
            "attempt_no": attempt,
            "revision_no": rev,
            "name": name,
            "resource_id": str(role),
            "instance_id": str(inst) if inst else None,
            "version": version,
            "state": STATES.get(state, "unknown"),
            "message": text,
        }
        for t, attempt, rev, name, role, inst, version, state, text in rows
    ]


def _results(db, args):
    rows = db.execute(
        f"""WITH history AS ({EVENTS})
        SELECT h.event_id,h.task_id,h.attempt_no,coalesce(x.version,1),
            CASE WHEN octet_length(o.body)<=4096 THEN o.body END,octet_length(o.body)>4096
        FROM history h
        LEFT JOIN expert_output o ON h.kind='task.done' AND (h.scope_id,h.task_id,h.attempt_no,h.event_id)=
            (o.scope_id,o.task_id,o.attempt_no,o.event_id)
        LEFT JOIN result_scope x ON h.kind='tool.finished' AND (h.scope_id,h.task_id,h.attempt_no,h.call_id)=
            (x.scope_id,x.task_id,x.attempt_no,x.call_id)
        WHERE h.event_id<=%(at)s AND (o.body IS NOT NULL OR x.error IS NOT NULL OR x.content IS NOT NULL OR x.structured IS NOT NULL)
        ORDER BY h.event_id""",
        args,
    ).fetchall()
    return [
        {
            "ref": str(e),
            "task_id": str(t),
            "attempt_no": a,
            "version": v,
            "excerpt": text,
            "truncated": bool(truncated),
        }
        for e, t, a, v, text, truncated in rows
    ]


def _files(db, args):
    rows = db.execute(
        f"""WITH history AS MATERIALIZED ({EVENTS} WHERE e.event_id<=%(at)s)
        SELECT DISTINCT ON (f.file_id) f.file_id,v.version,f.name,f.revision_no
        FROM work_file f JOIN work_version v USING(scope_id,root_id,file_id)
        WHERE (f.scope_id,f.root_id)=(%(sid)s,%(root)s) AND f.deleted_at IS NULL AND NOT v.conflict
          AND EXISTS (SELECT FROM history h WHERE h.revision_no=f.revision_no)
          AND (v.from_input OR v.created_at<=%(time)s)
          AND (v.writer_task IS NULL OR EXISTS (SELECT FROM history h JOIN work_authors a USING(scope_id,task_id)
            WHERE (h.task_id,h.call_id)=(v.writer_task,v.call_id) AND h.kind='tool.finished' AND a.editable))
        ORDER BY f.file_id,v.version DESC""",
        args,
    ).fetchall()
    return [
        {"file_id": str(f), "version": v, "name": name, "revision_no": r}
        for f, v, name, r in rows
    ]


def _relations(db, args):
    edges = db.execute(
        """SELECT source_id,target_id,kind FROM task_edge
        WHERE (scope_id,root_id)=(%(sid)s,%(root)s) AND created_at<=%(time)s
          AND source_id=ANY(%(tasks)s) AND target_id=ANY(%(tasks)s)
        ORDER BY source_id,target_id,kind""",
        args,
    ).fetchall()
    candidates = db.execute(
        """SELECT c.task_id,c.resource_id,c.version,p.name FROM task_role_candidate c
        JOIN preset_release p USING(scope_id,resource_id,version)
        WHERE c.scope_id=%(sid)s AND c.task_id=ANY(%(tasks)s) AND c.created_at<=%(time)s AND p.available
        ORDER BY c.task_id,c.resource_id,c.version""",
        args,
    ).fetchall()
    return (
        [{"source": str(s), "target": str(t), "kind": k} for s, t, k in edges],
        [
            {"task_id": str(t), "resource_id": str(r), "version": v, "name": n}
            for t, r, v, n in candidates
        ],
    )


def frame(db, sid, root, upper, at):
    args = {"sid": sid, "root": root, "at": at}
    _accessible(db, args)
    if at > upper:
        raise _cursor_error()
    when = _event_times(db, args, upper, at).get(at)
    state = {
        "root_id": str(root),
        "upper": str(upper),
        "at": str(at),
        "time": when,
        "attempts": [],
        "results": [],
        "files": [],
        "edges": [],
        "candidates": [],
    }
    if when is None:
        return state
    args["time"] = when
    state["attempts"] = _attempts(db, args)
    state["results"] = _results(db, args)
    state["files"] = _files(db, args)
    edges, candidates = _relations(
        db, args | {"tasks": [int(row["task_id"]) for row in state["attempts"]]}
    )
    state.update(edges=edges, candidates=candidates)
    _accessible(db, args)
    return state
