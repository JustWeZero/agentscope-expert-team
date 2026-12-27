"""Task IDs identify dispatches. Labels never identify an attempt or a tool call."""

from collections import defaultdict
from hashlib import sha256
from typing import Literal

from app.identity import Rejected
from app.tasks.commands import _cancel_dispatch
from app.tasks.queries import _details
from contracts.tasks import TaskAction

ACTIVE = ("ready", "running", "waiting")


class Stop(TaskAction):
    scope: Literal["attempt", "branch", "all"]


def missing():
    return Rejected(404, "not_found", "找不到任务或当前版本已不可用。")


def graph(db, sid, root):
    rows = db.execute(
        """
        SELECT anchor.conversation_id,r.root_id,t.task_id,coalesce(i.instance_id,r.instance_id),
          t.resource_id,p.name,t.version,t.revision_no,t.attempt_no,t.stop_epoch,t.state,
          r.state IN ('active','waiting') AND (r.revision_no,r.stop_epoch)=(t.revision_no,t.stop_epoch)
        FROM root_task anchor JOIN conversation c USING(scope_id,conversation_id)
        JOIN root_task r USING(scope_id,conversation_id)
        JOIN task t ON (t.scope_id,t.root_id)=(r.scope_id,r.root_id)
        JOIN preset_release p ON (p.scope_id,p.resource_id,p.version)=(t.scope_id,t.resource_id,t.version)
        LEFT JOIN task_instance u ON (u.scope_id,u.task_id)=(t.scope_id,t.task_id)
        LEFT JOIN chat_instance i ON (i.scope_id,i.instance_id,i.conversation_id,i.resource_id,i.version)=
            (r.scope_id,u.instance_id,r.conversation_id,t.resource_id,t.version)
        WHERE anchor.scope_id=%s AND anchor.root_id=%s AND c.trial_id IS NULL AND p.available
          AND (u.instance_id IS NULL OR i.instance_id IS NOT NULL)
        ORDER BY r.root_id,t.task_id""",
        (sid, root),
    ).fetchall()
    if not any(row[1] == root for row in rows):
        raise missing()
    nodes = {}
    live = set()
    for (
        cid,
        r,
        tid,
        inst,
        rid,
        name,
        version,
        rev,
        attempt,
        epoch,
        state,
        active,
    ) in rows:
        nodes[tid] = dict(
            task_id=str(tid),
            root_id=str(r),
            instance_id=str(inst) if inst else None,
            role_id=str(rid),
            name=name,
            version=version,
            parent_id=None,
            revision_no=rev,
            attempt_no=attempt,
            stop_epoch=str(epoch),
            state=state,
            attempts=[],
        )
        if active and state in ACTIVE:
            live.add(tid)
    ids = list(nodes)
    attempts = {}
    for tid, no, created in db.execute(
        """SELECT task_id,attempt_no,created_at FROM attempt
             WHERE scope_id=%s AND task_id=ANY(%s) ORDER BY task_id,attempt_no""",
        (sid, ids),
    ):
        n = nodes[tid]
        current = no == n["attempt_no"]
        attempt = dict(
            attempt_no=no,
            revision_no=n["revision_no"],
            created_at=created,
            state=n["state"] if current else "failed",
            tools=[],
            results=[],
            files=[],
            allowed_actions=["attempt", "branch", "all"]
            if current and tid in live
            else [],
        )
        attempts[tid, no] = attempt
        n["attempts"].append(attempt)
    edges, candidates = _relations(db, sid, nodes)
    recent = _timeline(db, sid, nodes, attempts)
    _files(db, sid, ids, attempts)
    return dict(
        root_id=str(root),
        conversation_id=str(rows[0][0]),
        nodes=list(nodes.values()),
        edges=edges,
        candidates=candidates,
        recent=recent,
    )


def _relations(db, sid, nodes):
    ids = list(nodes)
    edges = []
    called = set()
    rows = db.execute(
        """
        SELECT source_id,target_id,kind,1 FROM task_edge
          WHERE scope_id=%s AND source_id=ANY(%s) AND target_id=ANY(%s)
        UNION ALL
        SELECT m.source_task_id,d.recipient_task_id,'message',count(*)
          FROM task_message m JOIN task_message_delivery d USING(scope_id,source_event_id)
          WHERE m.scope_id=%s AND m.source_task_id=ANY(%s) AND d.recipient_task_id=ANY(%s)
          GROUP BY m.source_task_id,d.recipient_task_id
        ORDER BY 1,2,3""",
        (sid, ids, ids, sid, ids, ids),
    )
    for a, b, kind, count in rows:
        if kind == "delegate":
            nodes[b]["parent_id"] = str(a)
            called.add((a, nodes[b]["role_id"], nodes[b]["version"]))
        edges.append(
            dict(
                source=str(a),
                target=str(b),
                kind=kind,
                count=count,
                state=nodes[b]["state"],
            )
        )
    candidates = [
        dict(
            task_id=str(tid),
            role_id=str(role),
            version=version,
            name=name,
            called=(tid, str(role), version) in called,
        )
        for tid, role, version, name in db.execute(
            """
            SELECT c.task_id,c.resource_id,c.version,p.name FROM task_role_candidate c
            JOIN preset_release p USING(scope_id,resource_id,version)
            WHERE c.scope_id=%s AND c.task_id=ANY(%s) AND p.available ORDER BY c.task_id,c.resource_id,c.version""",
            (sid, ids),
        )
    ]
    return edges, candidates


def _timeline(db, sid, nodes, attempts):
    ids = list(nodes)
    rows = db.execute(
        """WITH recent_events AS MATERIALIZED (
               SELECT event_id,task_id,attempt_no,kind,occurred_at,call_alias,step_no
               FROM event WHERE scope_id=%s AND task_id=ANY(%s)
                 AND kind NOT IN ('tool.started','tool.delta','tool.finished')
               ORDER BY event_id DESC LIMIT 100
           )
           SELECT * FROM recent_events
           UNION ALL
           SELECT event_id,task_id,attempt_no,kind,occurred_at,call_alias,step_no
           FROM event WHERE scope_id=%s AND task_id=ANY(%s)
             AND (kind IN ('tool.started','tool.delta','tool.finished')
               OR (kind='task.done' AND event_id < (SELECT min(event_id) FROM recent_events)))
           ORDER BY event_id DESC""",
        (sid, ids, sid, ids),
    ).fetchall()
    calls = [row[0] for row in rows if row[3].startswith("tool.")]
    details = _details(db, sid, calls)
    editions = (
        {
            event: version
            for event, version in db.execute(
                """
        SELECT e.event_id,coalesce(x.version,1) FROM event e JOIN result_scope x USING(scope_id,task_id,attempt_no,call_id)
        WHERE e.scope_id=%s AND e.event_id=ANY(%s) AND e.kind='tool.finished'
          AND (x.error IS NOT NULL OR x.structured IS NOT NULL OR x.content IS NOT NULL)""",
                (sid, calls),
            )
        }
        if calls
        else {}
    )
    recent = []
    tools = {}
    for event, tid, attempt, kind, at, alias, step in rows:
        record = attempts.get((tid, attempt))
        if record is None:
            continue
        eid = str(event)
        if kind.startswith("tool."):
            info = details.get(eid) or {}
            tool = info.get("tool")
            if not tool or not alias:
                continue
            identity = (tid, attempt, alias)
            if identity not in tools:
                call = dict(
                    call_id=alias,
                    name=tool["name"],
                    step_no=info.get("step_no") or step,
                    state="running",
                    started_at=None,
                    finished_at=None,
                    event_id=eid,
                )
                record["tools"].append(call)
                tools[identity] = call
            call = tools[identity]
            if kind == "tool.started":
                call["started_at"] = at
            if kind == "tool.finished":
                call.update(
                    finished_at=at, state="failed" if tool.get("error") else "done"
                )
        if kind == "task.done" or event in editions:
            record["results"].append(
                dict(
                    root_id=nodes[tid]["root_id"],
                    ref=eid,
                    version=editions.get(event, 1),
                )
            )
        if len(recent) < 100:
            recent.append(
                dict(
                    event_id=eid,
                    task_id=str(tid),
                    attempt_no=attempt,
                    kind=kind,
                    occurred_at=at,
                    call_id=alias,
                )
            )
    return recent


def _files(db, sid, ids, attempts):
    for tid, no, fid, version, name in db.execute(
        """
        SELECT DISTINCT t.task_id,t.attempt_no,f.file_id,v.version,f.name
        FROM task t JOIN work_file f USING(scope_id,root_id,revision_no)
        JOIN work_version v USING(scope_id,root_id,file_id)
        WHERE t.scope_id=%s AND t.task_id=ANY(%s) AND f.deleted_at IS NULL
          AND (v.writer_task=t.task_id OR (v.from_input AND t.task_id=(
              SELECT min(a.task_id) FROM task a WHERE
                 (a.scope_id,a.root_id,a.revision_no)=(t.scope_id,t.root_id,t.revision_no))) OR EXISTS (
            SELECT FROM work_recipients w WHERE (w.scope_id,w.root_id,w.task_id,w.file_id,w.version)=
            (t.scope_id,t.root_id,t.task_id,f.file_id,v.version)))
          AND (v.writer_task IS NULL OR EXISTS (
            SELECT FROM work_authors a WHERE (a.scope_id,a.root_id,a.task_id)=(v.scope_id,v.root_id,v.writer_task)
             AND a.editable)) ORDER BY 1,2,3,4""",
        (sid, ids),
    ):
        attempts[tid, no]["files"].append(
            dict(file_id=str(fid), version=version, name=name)
        )


def descendants(edges, start):
    children = defaultdict(set)
    for parent, child in edges:
        children[parent].add(child)
    seen = set()
    stack = [start]
    while stack:
        item = stack.pop()
        if item in seen:
            continue
        seen.add(item)
        stack.extend(children[item] - seen)
    return seen


def _public_stops(db, sid, tid, stopped):
    visible = [
        row[0]
        for row in db.execute(
            """
        SELECT t.task_id FROM task t JOIN preset_release p USING(scope_id,resource_id,version)
         WHERE t.scope_id=%s AND t.task_id=ANY(%s) AND p.available ORDER BY t.task_id
        """,
            (sid, stopped),
        )
    ]
    if tid not in visible:
        raise missing()
    return {"stopped": list(map(str, visible))}


def stop(db, sid, root, key, body):
    tid = int(body.task_id)
    digest = sha256(f"{root}/{body.model_dump_json()}".encode()).digest()
    nonce = sha256(key.encode()).digest()
    db.execute(
        "SELECT pg_advisory_xact_lock(%s)", (int.from_bytes(nonce[:8], signed=True),)
    )
    prior = db.execute(
        "SELECT request_hash,stopped FROM graph_stop WHERE scope_id=%s AND key_hash=%s",
        (sid, nonce),
    ).fetchone()
    if prior:
        if prior[0] != digest:
            raise Rejected(
                409, "idempotency_conflict", "此操作键已经用于另一项停止操作。"
            )
        return _public_stops(db, sid, tid, prior[1])
    tasks = db.execute(
        """SELECT task_id,attempt_no,revision_no,stop_epoch,state FROM task
          WHERE scope_id=%s AND root_id=%s ORDER BY task_id FOR UPDATE""",
        (sid, root),
    ).fetchall()
    current = db.execute(
        """SELECT r.state,r.revision_no,r.stop_epoch FROM root_task r
        JOIN conversation c USING(scope_id,conversation_id) WHERE r.scope_id=%s AND r.root_id=%s AND c.trial_id IS NULL
          AND EXISTS (SELECT FROM task t JOIN preset_release p USING(scope_id,resource_id,version)
           WHERE (t.scope_id,t.root_id,t.task_id)=(r.scope_id,r.root_id,%s) AND p.available) FOR UPDATE OF r""",
        (sid, root, tid),
    ).fetchone()
    if not current:
        raise missing()
    state, rev, epoch = current
    active = {
        t: a
        for t, a, r, e, status in tasks
        if (r, e) == (rev, epoch) and status in ACTIVE
    }
    if state not in ("active", "waiting") or (rev, epoch, active.get(tid)) != (
        body.revision_no,
        int(body.stop_epoch),
        body.attempt_no,
    ):
        raise Rejected(409, "stale_action", "原尝试已变化，请刷新任务图。")
    selected = {tid}
    if body.scope == "all":
        selected = set(active)
    elif body.scope == "branch":
        edges = db.execute(
            """SELECT source_id,target_id FROM task_edge
           WHERE scope_id=%s AND root_id=%s AND revision_no=%s AND kind='delegate'""",
            (sid, root, rev),
        )
        selected = descendants(edges, tid).intersection(active)
    if len(selected) == len(active):
        db.execute(
            "UPDATE root_task SET state='cancelled',stop_epoch=stop_epoch+1 WHERE scope_id=%s AND root_id=%s",
            (sid, root),
        )
    for target in sorted(selected):
        db.execute(
            """UPDATE task SET state='cancelled',holder=NULL,claimed_at=NULL,due=NULL
                     WHERE scope_id=%s AND task_id=%s""",
            (sid, target),
        )
        db.execute(
            """UPDATE question SET closed_at=clock_timestamp()
                     WHERE scope_id=%s AND task_id=%s AND attempt_no=%s AND closed_at IS NULL""",
            (sid, target, active[target]),
        )
        _cancel_dispatch(db, sid, target, active[target], rev, epoch)
    db.execute(
        "INSERT INTO graph_stop(scope_id,key_hash,root_id,request_hash,stopped) VALUES(%s,%s,%s,%s,%s)",
        (sid, nonce, root, digest, sorted(selected)),
    )
    return _public_stops(db, sid, tid, sorted(selected))
