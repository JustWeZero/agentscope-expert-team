"""A result is the immutable output of one completion event, under current permissions."""

import json

from app.identity import Rejected
from .render import INLINE_LIMIT, inspect

# The event ID identifies the output even when multiple tools run in the same step.
RESULTS = """
    SELECT e.event_id,t.task_id,e.attempt_no,t.revision_no,e.occurred_at,
           t.resource_id,t.version,b.name,x.name,coalesce(x.version,1),x.error,
           o.body,x.content,x.structured,x.detail
    FROM task t JOIN root_task r USING(scope_id,root_id)
    JOIN conversation c USING(scope_id,conversation_id)
    JOIN preset_release b ON (b.scope_id,b.resource_id,b.version)=(t.scope_id,t.resource_id,t.version)
    JOIN event e ON (e.scope_id,e.task_id)=(t.scope_id,t.task_id)
    -- Keep the lookup correlated: the row policy checks every pinned source.
    -- Flattening this join can repeat those checks for unrelated events.
    LEFT JOIN LATERAL (
        SELECT body FROM expert_output
        WHERE e.kind='task.done' AND
            (scope_id,task_id,attempt_no,event_id)=(e.scope_id,e.task_id,e.attempt_no,e.event_id)
        OFFSET 0
    ) o ON true
    LEFT JOIN result_scope x ON e.kind='tool.finished' AND
        (x.scope_id,x.root_id,x.task_id,x.attempt_no,x.call_id)=
        (t.scope_id,t.root_id,e.task_id,e.attempt_no,e.call_id)
    WHERE t.scope_id=%(sid)s AND t.root_id=%(root)s AND c.trial_id IS NULL AND b.available
        AND e.kind IN ('task.done','tool.finished')
        AND (%(artifact)s::bigint IS NULL OR e.event_id=%(artifact)s)
        AND (o.body IS NOT NULL OR x.error IS NOT NULL OR x.structured IS NOT NULL OR x.content IS NOT NULL)
    ORDER BY e.event_id DESC
"""


def _source_files(db, sid, root):
    rows = db.execute(
        """
        SELECT DISTINCT w.task_id,w.attempt_no,w.file_id,w.version,f.name
        FROM result_files w JOIN work_file f USING(scope_id,root_id,file_id)
        JOIN work_version v ON (v.scope_id,v.root_id,v.file_id,v.version)=
          (w.scope_id,w.root_id,w.file_id,w.version)
        WHERE w.scope_id=%s AND w.root_id=%s AND NOT v.conflict
          AND (v.writer_task IS NULL OR EXISTS(
            SELECT FROM work_authors a WHERE (a.scope_id,a.root_id,a.task_id)=(w.scope_id,w.root_id,v.writer_task) AND a.editable))
        ORDER BY w.task_id,w.file_id,w.version""",
        (sid, root),
    )
    files = {}
    for task, attempt, fid, version, name in rows:
        files.setdefault((task,attempt), []).append(
            dict(file_id=str(fid), version=version, name=name)
        )
    return files


def _body(answer, content, structured, detail, error):
    if error:
        return detail or error
    if answer is not None:
        return answer
    if content is not None:
        return content
    if set(structured) == {"value"} and isinstance(structured["value"], str):
        return structured["value"]
    return json.dumps(structured, ensure_ascii=False, separators=(",", ":"))


def read(db, sid, root, artifact=None, version=None):
    args = {"sid": sid, "root": root, "artifact": artifact}
    rows = db.execute(RESULTS, args).fetchall()
    files = _source_files(db, sid, root) if any(r[11] is not None for r in rows) else {}
    items = []
    for (
        event,
        task,
        attempt,
        revision,
        at,
        rid,
        release,
        producer,
        tool,
        edition,
        error,
        answer,
        content,
        structured,
        detail,
    ) in rows:
        if version is not None and edition != version:
            continue
        text = _body(answer, content, structured, detail, error)
        size = len(text.encode("utf8"))
        kind, state = inspect(text, error)
        item = dict(
            root_id=str(root),
            artifact_id=str(event),
            version=edition,
            created_at=at,
            task_id=str(task),
            attempt_no=attempt,
            revision_no=revision,
            producer=producer,
            resource_id=str(rid),
            resource_version=release,
            tool=tool,
            verification=state,
            error=error,
            size_bytes=size,
            kind=kind,
            files=files.get((task,attempt), []) if answer is not None else [],
            inline=text if size <= INLINE_LIMIT else None,
        )
        if artifact is not None:
            return item, text
        items.append(item)
    if artifact is not None:
        raise Rejected(404, "not_found", "找不到此成果版本，请检查任务与当前授权。")
    return {"items": items}
