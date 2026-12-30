"""Create an independent root with immutable, owner-selected read-only inputs."""

from app import results
from app.conversations import files
from app.identity import Rejected
from contracts.tasks import InstanceSelection, Submit


def changed():
    return Rejected(409, "source_changed", "来源版本或授权已变化，请重新选择可用成果。")


def source(db, sid, root, *, lock=False):
    row = db.execute(
        """SELECT r.conversation_id,r.revision_no,r.state,c.entry_mode
        FROM root_task r JOIN conversation c USING(scope_id,conversation_id)
        WHERE r.scope_id=%s AND r.root_id=%s AND c.trial_id IS NULL"""
        + (" FOR UPDATE OF c FOR SHARE OF r" if lock else ""),
        (sid, root),
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到此目标，请检查当前空间。")
    return row


def eligible(db, sid, root, revision):
    tasks = {
        (str(task), attempt)
        for task, attempt in db.execute(
            """SELECT task_id,attempt_no FROM task
           WHERE (scope_id,root_id,revision_no)=(%s,%s,%s) AND state='done'""",
            (sid, root, revision),
        )
    }
    if not tasks:
        return []
    items = [
        item
        for item in results.read(db, sid, root)["items"]
        if (item["task_id"], item["attempt_no"]) in tasks and not item["error"]
    ]

    delivery = db.execute(
        """SELECT sources FROM team_delivery
           WHERE (scope_id,root_id,revision_no)=(%s,%s,%s)""",
        (sid, root, revision),
    ).fetchone()
    if not delivery:
        return items
    sealed = {ref["ref"]: ref for ref in delivery[0] if ref["root_id"] == str(root)}
    return [
        item
        | {
            "files": [
                f for f in item["files"] if f in sealed[item["artifact_id"]]["files"]
            ]
        }
        for item in items
        if item["artifact_id"] in sealed
    ]


def pending(db, sid, root):
    return db.execute(
        """WITH RECURSIVE chain(scope_id,root_id) AS (
               SELECT %s::bigint,%s::bigint UNION ALL
               SELECT g.scope_id,g.source_root_id FROM chain c JOIN goal_origin g USING(scope_id,root_id)
           )
           SELECT count(*) FROM chain JOIN pending_writes USING(scope_id,root_id)""",
        (sid, root),
    ).fetchone()[0]


def valid(db, sid, root):
    return db.execute("SELECT goal_valid(%s,%s)", (sid, root)).fetchone()[0]


def detail(db, sid, root):
    cid, revision, state, mode = source(db, sid, root)
    if not valid(db, sid, root):
        raise changed()
    can_reopen = state in ("done", "partial", "failed", "cancelled") and mode != "once"
    origin = db.execute(
        """SELECT source_root_id,source_revision_no FROM goal_origin
                            WHERE scope_id=%s AND root_id=%s""",
        (sid, root),
    ).fetchone()
    inputs = []
    if origin:
        inputs = [
            {
                "input_no": pos,
                "artifact_id": str(artifact),
                "version": edition,
                "file_id": str(fid) if fid else None,
                "file_version": version,
                "name": name or tool or producer,
            }
            for pos, artifact, edition, fid, version, name, tool, producer in db.execute(
                """SELECT input_no,artifact_id,version,file_id,file_version,name,tool,producer FROM goal_material
                   WHERE scope_id=%s AND root_id=%s ORDER BY input_no""",
                (sid, root),
            )
        ]
    return {
        "root_id": str(root),
        "conversation_id": str(cid),
        "revision_no": revision,
        "can_reopen": can_reopen,
        "pending": pending(db, sid, root),
        "source_root_id": str(origin[0]) if origin else None,
        "source_revision_no": origin[1] if origin else None,
        "inputs": inputs,
        "items": eligible(db, sid, root, revision) if can_reopen else [],
    }


def review_source(db, sid, conversation_id, body, *, lock=False):
    root = int(body.source_root_id)
    cid, revision, state, mode = source(db, sid, root, lock=lock)
    if (str(cid), revision) != (conversation_id, body.source_revision_no) or mode == "once":
        raise changed()
    if state not in ("done", "partial", "failed", "cancelled"):
        raise Rejected(
            409, "goal_active", "目标尚未结束，可补充信息、修改目标或发送独立消息。"
        )
    if not valid(db, sid, root):
        raise changed()
    reviewed = dict(source_root_id=str(root), source_revision_no=revision, sources=[])
    if not body.sources:
        return mode, reviewed, []
    available = {a["artifact_id"]: a for a in eligible(db, sid, root, revision)}
    rows = []
    for ref in body.sources:
        item = available.get(ref.artifact_id)
        if not item or (item["task_id"], item["attempt_no"], item["version"]) != (
            ref.task_id,
            ref.attempt_no,
            ref.version,
        ):
            raise changed()
        files_seen = {(x["file_id"], x["version"]): x["name"] for x in item["files"]}
        result = dict(ref.model_dump(), producer=item["producer"], tool=item["tool"])
        reviewed["sources"].append(result)
        pin = (int(ref.task_id), ref.attempt_no, int(ref.artifact_id), ref.version)
        rows.append((*pin, None, None))
        for f in result["files"]:
            key = f["file_id"], f["version"]
            if key not in files_seen:
                raise changed()
            f["name"] = files_seen[key]
            rows.append((*pin, int(f["file_id"]), f["version"]))
    return mode, reviewed, rows


def create(db, sid, body, digest, authorize):
    from app.tasks.commands import _create

    root = int(body.source_root_id)
    cid, revision = int(body.conversation_id), body.source_revision_no
    mode, reviewed, rows = review_source(db, sid, body.conversation_id, body, lock=True)
    options = body.model_dump(
        include={
            "message",
            "conversation_id",
            "resource_id",
            "version",
            "attachments",
            "draft_id",
            "fingerprint",
            "effort",
        }
    )
    if body.read_only:
        if "read_only" not in Submit.model_fields:
            raise Rejected(409, "permissions_changed", "当前目标不支持只读模式。")
        options["read_only"] = True
    selection = Submit(
        **options, command="submit", mode=mode, instance=InstanceSelection(mode="new")
    )
    images = authorize(selection, reviewed)
    target, _ = _create(db, sid, selection, digest)
    if body.attachments:
        files.bind(db, sid, selection, target)
    db.execute(
        "INSERT INTO goal_origin(scope_id,root_id,source_root_id,source_revision_no) VALUES (%s,%s,%s,%s)",
        (sid, target, root, revision),
    )
    if rows:
        with db.cursor() as cur:
            cur.executemany(
                """INSERT INTO goal_input(scope_id,root_id,input_no,source_root_id,source_revision_no,
                   task_id,attempt_no,artifact_id,version,file_id,file_version)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                [
                    (sid, target, n, root, revision, *row)
                    for n, row in enumerate(rows, 1)
                ],
            )
        if not valid(db, sid, target):
            raise changed()
        if (
            not images
            and db.execute(
                """SELECT FROM goal_material WHERE scope_id=%s AND root_id=%s
             AND mime LIKE 'image/%%'""",
                (sid, target),
            ).fetchone()
            is not None
        ):
            raise Rejected(
                409, "unsupported_image", "当前目标不能读取图片，请移除图片引用。"
            )
    return target, cid
