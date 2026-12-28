"""Select typed fields from completed attempts delivered to this supervisor."""

import re
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import Field

from app.identity import Rejected
from contracts.models.chat import parse_json
from contracts.tasks import Attempt


class Pick(Attempt):
    pointer: Annotated[str, Field(max_length=32000, pattern=r"^[^\x00]*$")]
    type: Literal["string", "integer", "number", "boolean"]


@dataclass(frozen=True)
class Delivered:
    artifact_id: int
    document: object


def scalar(document, pick: Pick):
    path = pick.pointer
    if (path and not path.startswith("/")) or re.search(r"~(?![01])", path):
        raise Rejected(422, "invalid_pointer", "成果路径不是有效的 JSON Pointer。")
    value = document
    for part in path.split("/")[1:]:
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif (
            isinstance(value, list)
            and re.fullmatch(r"0|[1-9][0-9]{0,8}", key)
            and int(key) < len(value)
        ):
            value = value[int(key)]
        else:
            raise Rejected(422, "field_missing", "已投递成果中没有指定字段。")
    allowed = {
        "string": (str,),
        "integer": (int,),
        "number": (int, float),
        "boolean": (bool,),
    }
    if type(value) not in allowed[pick.type]:
        raise Rejected(422, "invalid_scalar", "成果字段不是所需类型的标量。")
    return value


def delivered(db, sid, root, revision, parent, steps):
    requested = {
        (int(pick.task_id), pick.attempt_no)
        for step in steps
        for pick in step.inputs.values()
        if isinstance(pick, Pick)
    }
    if not requested:
        return {}
    rows = db.execute(
        """SELECT t.task_id,t.attempt_no,o.event_id,o.body
           FROM supervisor_receipt a JOIN task t
             ON (t.scope_id,t.task_id,t.attempt_no)=(a.scope_id,a.child_id,a.attempt_no)
           JOIN event e ON (e.scope_id,e.task_id,e.attempt_no)=(t.scope_id,t.task_id,t.attempt_no)
           JOIN expert_output o ON (o.scope_id,o.task_id,o.attempt_no,o.event_id)=(t.scope_id,t.task_id,t.attempt_no,e.event_id)
           JOIN preset_release p ON (p.scope_id,p.resource_id,p.version)=(t.scope_id,t.resource_id,t.version)
           WHERE (a.scope_id,a.task_id,t.root_id,t.revision_no)=(%s,%s,%s,%s)
             AND t.task_id=ANY(%s) AND a.state='done' AND t.state='done' AND p.available
             AND e.kind='task.done' AND o.body IS NOT NULL AND o.final_request_id IS NOT NULL""",
        (sid, parent, root, revision, list({tid for tid, _ in requested})),
    )
    try:
        results = {
            (tid, n): Delivered(event, parse_json(text)) for tid, n, event, text in rows
        }
    except (ValueError, RecursionError):
        raise Rejected(
            422, "invalid_result", "选取字段需要无歧义的 JSON 成果。"
        ) from None
    if requested != results.keys():
        raise Rejected(
            403, "source_unavailable", "仅能引用当前主管已收到且仍获授权的成果。"
        )
    return results
