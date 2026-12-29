"""Bound model feedback and reveal only approved, task-local result details."""

import json
import re
from dataclasses import dataclass

from psycopg.types.json import Jsonb

from app.identity import Rejected
from contracts.tasks import Segment

SENSITIVE = re.compile(
    r"(?i)password|passwd|secret|credential|token|authorization|api[_ -]?key|"
    r"private[_ -]?key|cookie|sensitive|密钥|密码|口令|凭据"
)
ERRORS = {
    "not_found": "没有找到指定记录。",
    "invalid_arguments": "参数不符合工具定义。",
    "unavailable": "工具暂时不可用。",
    "denied": "该工具已不可用。",
    "tool_error": "本次工具调用失败。",
}


def clean(value):
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items() if not SENSITIVE.search(k)}
    if isinstance(value, list):
        return [clean(v) for v in value]
    if isinstance(value, str):
        return "".join(
            line if not SENSITIVE.search(line) else "[已隐藏]\n"
            for line in value.splitlines(keepends=True)
        ).replace("\0", "")
    return value


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


@dataclass(frozen=True)
class Outcome:
    model: str
    detail: str | None = None
    structured: dict | None = None
    error: str | None = None
    content: str | None = None


def disclose(data, *, public, chars=512, control=False):
    """Keep short, successful responses wire-compatible with the read adapter."""
    if control and data.get("operation") != "call":
        # A discovery response belongs only to the authorized model context.
        private = encode(data)
        if len(private) > 32000:
            return Outcome(encode({"error": "definition_too_large"}))
        return Outcome(private)
    if data.get("error"):
        code = data["error"]
        if not isinstance(code, str) or code not in ERRORS:
            code = "tool_error"
        return Outcome(encode({"error": code}), ERRORS[code], error=code)
    value = clean(data.get("value"))
    full = value if isinstance(value, str) else encode(value)
    if len(full) > 1_000_000:
        return disclose({"error": "tool_error"}, public=False)
    payload = {"value": value}
    if data.get("end") is True:
        payload["end"] = True
    truncated = len(encode(payload)) > chars
    if truncated:
        payload = {
            "value": full[:chars],
            "truncated": True,
            "total": len(full),
            "hint": "已截断，请按任务内结果版本分段读取。"
            if public
            else "结果已截断。",
        }
    structured = value if isinstance(value, dict) else {"value": value}
    if not public or len(encode(structured).encode()) > 4096:
        structured = None
    return Outcome(
        encode(payload),
        full[:1024] if public else None,
        structured,
        content=full if public and (truncated or structured is None) else None,
    )


def native_result(name, data):
    public = name.startswith("file_") or name in ("current_date", "calculate")
    if data.get("error") or data.get("status") in ("timeout", "conflict"):
        error = disclose({"error": data.get("error", "tool_error")}, public=public)
        return Outcome(encode(data), error.detail, error=error.error)
    safe = clean(data)
    if name in ("read_job", "read_job_child"):
        return Outcome(encode(safe))
    projected = disclose({"value": safe}, public=public, chars=4096)
    return Outcome(
        encode(safe) if len(encode(safe)) <= 4096 else projected.model,
        projected.detail,
        projected.structured,
        projected.error,
        projected.content,
    )


def persist(turn, pending, outcome):
    turn.db.execute(
        """INSERT INTO tool_result(scope_id,task_id,call_id,name,error,detail,structured,content)
           VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            *turn.key[:2],
            pending.id,
            pending.name,
            outcome.error,
            outcome.detail,
            Jsonb(outcome.structured) if outcome.structured is not None else None,
            outcome.content,
        ),
    )


def read_segment(
    db, scope, root_id, ref, task_id, attempt_no, revision_no, version, offset, limit
):
    row = db.execute(
        """WITH selected AS (
               SELECT content,length(content) AS total FROM result_scope
               WHERE (scope_id,root_id,task_id,attempt_no,revision_no,ref,version)
                 =(%s,%s,%s,%s,%s,%s,%s) AND content IS NOT NULL
           ), sliced AS (
               SELECT *, CASE WHEN %s<0 THEN greatest(0,total+%s) ELSE %s END AS start_at FROM selected
           )
           SELECT substring(content FROM start_at+1 FOR %s),start_at,total FROM sliced""",
        (
            scope,
            int(root_id),
            int(task_id),
            attempt_no,
            revision_no,
            ref,
            version,
            offset,
            offset,
            offset,
            limit,
        ),
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到结果，请检查任务与当前权限。")
    text, start, total = row
    if start > total:
        raise Rejected(422, "invalid_input", "读取位置超出结果长度。")
    return Segment(
        text=text,
        offset=start,
        total=total,
        has_more=start + len(text) < total,
        version=version,
    )
