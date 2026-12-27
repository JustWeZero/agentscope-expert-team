"""A role is an expert resource within one membership. History also pins the instance."""

from hashlib import sha256

from pydantic import Field, model_validator

from app import results
from app.identity import Rejected
from contracts.tasks import Id, Wire
from contracts.tools.native import Name, Text


class Origin(Wire):
    artifact_id: Id
    version: int = Field(ge=1, le=2**31 - 1)


class Save(Wire):
    key: Name
    value: Text | None = None
    expected_version: int = Field(ge=0, le=2**31 - 2)
    source: Origin | None = None

    @model_validator(mode="after")
    def validate_content(self):
        if self.source:
            if self.expected_version or self.value is not None:
                raise ValueError("a source creates a new record")
        elif not self.value or not self.value.strip():
            raise ValueError("missing note")
        return self


def authority(db, sid, root):
    row = db.execute(
        "SELECT resource_id,version,instance_id,name,tools FROM memory_access WHERE scope_id=%s AND root_id=%s",
        (sid, root),
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "当前任务没有可用的实例或发布版本。")
    rid, version, instance, name, tools = row
    return dict(
        resource_id=str(rid),
        version=version,
        instance_id=str(instance),
        name=name,
        read=bool({"recall", "search_memory"}.intersection(tools)),
        write="remember" in tools,
        history=bool({"history", "instance_history"}.intersection(tools)),
    )


def require(db, sid, root, action):
    role = authority(db, sid, root)
    if not role[action]:
        raise Rejected(403, "memory_permission", "此角色的当前发布版未授权这项操作。")
    return int(role["resource_id"])


def search(db, sid, rid, q="", after="", limit=20):
    rows = db.execute(
        """SELECT name,body,version,source_root,source_event,source_version FROM memory_records
          WHERE scope_id=%s AND resource_id=%s AND name COLLATE "C">%s
          AND (strpos(lower(name),lower(%s))>0 OR strpos(lower(body),lower(%s))>0)
          ORDER BY name COLLATE "C" LIMIT %s""",
        (sid, rid, after, q, q, limit + 1),
    ).fetchall()
    items = [
        dict(
            key=name,
            value=body,
            version=version,
            source=(
                dict(root_id=str(root), artifact_id=str(event), version=edition)
                if root
                else None
            ),
        )
        for name, body, version, root, event, edition in rows[:limit]
    ]
    return dict(items=items, next=items[-1]["key"] if len(rows) > limit else None)


def history(db, sid, root, rid, before=None, limit=10):
    rows = db.execute(
        """SELECT o.event_id,r.root_id,r.revision_no,rev.message,o.body,t.attempt_no
           FROM root_task anchor JOIN root_task r USING(scope_id,conversation_id,instance_id)
           JOIN revision rev ON (rev.scope_id,rev.root_id,rev.revision_no)=(r.scope_id,r.root_id,r.revision_no)
           JOIN task t ON (t.scope_id,t.root_id,t.revision_no)=(r.scope_id,r.root_id,r.revision_no)
           JOIN expert_output o ON (o.scope_id,o.task_id,o.attempt_no)=(t.scope_id,t.task_id,t.attempt_no)
           JOIN event e ON (e.scope_id,e.task_id,e.attempt_no,e.event_id)=(o.scope_id,o.task_id,o.attempt_no,o.event_id)
           JOIN preset_release p ON (p.scope_id,p.resource_id,p.version)=(t.scope_id,t.resource_id,t.version)
           WHERE (anchor.scope_id,anchor.root_id,t.resource_id)=(%s,%s,%s) AND p.available AND t.state='done'
             AND r.state='done' AND e.kind='task.done' AND o.body IS NOT NULL
             AND t.task_id=(SELECT min(a.task_id) FROM task a WHERE
                  (a.scope_id,a.root_id,a.revision_no)=(r.scope_id,r.root_id,r.revision_no))
             AND (%s::bigint IS NULL OR o.event_id<%s)
           ORDER BY o.event_id DESC LIMIT %s""",
        (sid, root, rid, before, before, limit + 1),
    ).fetchall()
    items = [
        dict(
            event_id=str(e),
            root_id=str(r),
            revision_no=rev,
            message=m,
            answer=a,
            attempt_no=attempt,
        )
        for e, r, rev, m, a, attempt in rows[:limit]
    ]
    return dict(items=items, next=items[-1]["event_id"] if len(rows) > limit else None)


def save(db, sid, root, key, note):
    rid = require(db, sid, root, "write")
    args = (sid, sha256(key.encode()).digest())
    digest = sha256(f"{root}/{note.model_dump_json()}".encode()).digest()
    db.execute(
        "SELECT pg_advisory_xact_lock(%s)", (int.from_bytes(args[1][:8], signed=True),)
    )
    old = db.execute(
        "SELECT request_hash,version FROM memory_receipt WHERE scope_id=%s AND key_hash=%s",
        args,
    ).fetchone()
    if old:
        if old[0] != digest:
            raise Rejected(409, "idempotency_conflict", "该消息键已用于不同的记忆。")
        return dict(version=old[1])
    source = note.source
    value = note.value
    if source:
        item, text = results.read(
            db, sid, root, int(source.artifact_id), source.version
        )
        if (
            int(item["resource_id"]) != rid
            or item["verification"] == "error"
            or not text.strip()
        ):
            raise Rejected(422, "invalid_source", "请选择此角色可用的非空成果。")
        value = text if len(text) <= 4096 else text[:4095] + "…"
    if note.expected_version:
        row = db.execute(
            """UPDATE native_memory m SET body=%s,version=m.version+1 FROM memory_records v
              WHERE (m.scope_id,m.resource_id,m.name,m.version)=(%s,%s,%s,%s)
                AND (v.scope_id,v.resource_id,v.name)=(m.scope_id,m.resource_id,m.name) RETURNING m.version""",
            (value, sid, rid, note.key, note.expected_version),
        ).fetchone()
    else:
        row = db.execute(
            """INSERT INTO native_memory(scope_id,resource_id,name,body,source_root,source_event,source_version)
              VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING version""",
            (
                sid,
                rid,
                note.key,
                value,
                root if source else None,
                int(source.artifact_id) if source else None,
                source.version if source else None,
            ),
        ).fetchone()
    if not row:
        raise Rejected(
            409,
            "version_conflict",
            "同名记忆已存在、已变更或来源不可见，请刷新后核对。",
        )
    db.execute(
        "INSERT INTO memory_receipt(scope_id,key_hash,root_id,request_hash,version) VALUES(%s,%s,%s,%s,%s)",
        (*args, root, digest, row[0]),
    )
    return dict(version=row[0])
