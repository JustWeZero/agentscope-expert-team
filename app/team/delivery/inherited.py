"""Resolve only the owner's pinned, delegated receipts from an earlier goal."""

from psycopg.rows import dict_row

from app import files, goals
from app.goals.runtime import require
from app.identity import Rejected
from app.team.policy import Evidence, assess
from app.team.replan import adopted
from contracts.agents import ResourceRef
from contracts.models.chat import parse_json


def _rows(db, sid, root):
    require(db, sid, root)
    with db.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """SELECT d.step_key AS key,d.candidate,b.inputs,g.body,g.source_root_id::text AS root_id,
                      g.source_revision_no AS revision_no,g.task_id::text,g.attempt_no,
                      g.artifact_id::text AS ref,g.version,g.file_id::text,g.file_version,
                      g.name,g.mime,g.object_key,g.digest,g.size_bytes
                 FROM goal_material g JOIN delegated_tools d ON (d.scope_id,d.target_id)=(g.scope_id,g.task_id)
                 JOIN replan_branches b ON (b.scope_id,b.root_id,b.task_id,b.attempt_no,b.revision_no)=
                     (g.scope_id,g.source_root_id,g.task_id,g.attempt_no,g.source_revision_no)
                 JOIN expert_output o ON (o.scope_id,o.task_id,o.attempt_no,o.event_id)=
                     (g.scope_id,g.task_id,g.attempt_no,g.artifact_id)
                WHERE (g.scope_id,g.root_id)=(%s,%s)
                  AND o.final_request_id IS NOT NULL AND b.state='done'
                ORDER BY g.input_no""",
            (sid, root),
        ).fetchall()


def sources(turn):
    refs = {}
    for row in _rows(turn.db, turn.key[0], int(turn.msg.root_id)):
        event = row["ref"]
        if row["file_id"] is None:
            fields = (
                "key",
                "root_id",
                "revision_no",
                "task_id",
                "attempt_no",
                "ref",
                "version",
            )
            refs[event] = {k: row[k] for k in fields} | {"files": []}
        else:
            refs[event]["files"].append(
                {
                    "file_id": row["file_id"],
                    "version": row["file_version"],
                    "name": row["name"],
                }
            )
    return list(refs.values())


def _evidence(db, sid, root, common_conditions):
    delivered = {}
    for row in _rows(db, sid, root):
        key = row["key"]
        if row["file_id"] is not None:
            if row["mime"] in files.TEXT:
                data = files.Content(
                    row["object_key"], row["digest"], row["size_bytes"]
                )
                try:
                    delivered[key].files[row["name"]] = files.read(data).decode("utf8")
                except (Rejected, UnicodeError):
                    delivered[key].files.pop(row["name"], None)
            continue
        if key in delivered or row["inputs"] is None:
            raise goals.changed()
        try:
            outputs = parse_json(row["body"])
        except (ValueError, RecursionError):
            outputs = {}
        delivered[key] = Evidence(
            ResourceRef.model_validate(row["candidate"]),
            adopted(row["inputs"], outputs, common_conditions),
            outputs if isinstance(outputs, dict) else {},
        )
    return delivered


def inherited(turn, common_conditions):
    return _evidence(turn.db, turn.key[0], int(turn.msg.root_id), common_conditions)


def prerequisites(db, sid, root, authority):
    origin = db.execute(
        "SELECT source_root_id FROM goal_origin WHERE (scope_id,root_id)=(%s,%s)",
        (sid, root),
    ).fetchone()
    if not origin:
        return frozenset()
    if goals.pending(db, sid, origin[0]):
        raise Rejected(
            409,
            "verification_pending",
            "原目标有未决写入，只按原操作号核实，不得重新派工。",
        )
    doc, options, _ = authority
    selected = _evidence(db, sid, root, doc.team.common_conditions)
    if not selected:
        return frozenset()
    steps = [
        step.model_copy(update={"depends_on": []})
        for step in doc.team.steps
        if step.key in selected
    ]
    contract = doc.team.model_copy(update={"steps": steps})
    gaps = assess(doc.model_copy(update={"team": contract}), options, selected)
    if gaps:
        raise Rejected(409, "source_incomplete", "；".join(gaps))
    return frozenset(selected)
