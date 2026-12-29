"""Workspace editor with workspace-wide serialization and immutable revision history."""

from psycopg.types.json import Jsonb

from app.catalog import agents, shared
from app.catalog.releases import bindings
from app.identity import Rejected
from app.team import policy
from contracts.agents import AgentContent, ConnectionRef, DraftView, NativeRef, PermissionSummary
from contracts.tools.mcp import SkillRef


def scope(user):
    return user.scope.org_id, user.scope.workspace_id


def current(db, key, expected=None, *, lock=False):
    row = db.execute(
        """SELECT d.kind,d.revision,r.content FROM space_agent d JOIN space_agent_revision r
           USING(org_id,workspace_id,agent_id,revision) WHERE d.agent_id=%s"""
        + (" FOR UPDATE OF d" if lock else ""),
        (key,),
    ).fetchone()
    if not row:
        raise shared.missing()
    kind, revision, raw = row
    if expected is not None and expected != agents.draft_etag(str(key), revision):
        raise Rejected(412, "draft_changed", "空间草稿已更新，请比较两份内容后再继续。")
    return kind, revision, AgentContent.model_validate(raw)


def validate(kind, doc):
    if kind not in ("native", "external", "supervisor"):
        raise Rejected(409, "unsupported_kind", "当前空间支持主管、原生专家和外部专家。")
    try:
        doc.check_kind(kind)
    except ValueError:
        raise Rejected(422, "invalid_input", "请检查本类型可用的依赖。") from None
    if (
        doc.model
        and doc.model.origin != "shared"
        or doc.job_connection and doc.job_connection.origin != "shared"
        or doc.connection and (not isinstance(doc.connection, ConnectionRef) or doc.connection.origin != "shared")
        or any(not isinstance(t, NativeRef) for t in doc.tools)
        or any(c.origin != "shared" or c.version is None for c in doc.candidates)
    ):
        raise Rejected(
            409, "private_dependency", "共享定义只能使用本空间发布的模型、候选和能力。"
        )


def unavailable():
    return Rejected(
        409,
        "dependency_unavailable",
        "依赖已停用、未发布或不属于本空间，请联系空间管理员并重新选择版本。",
    )


def project(doc, options, previous=None):
    return agents._summarize(*agents._visible(agents._selected(doc), options, previous))


def view(aid, kind, revision, doc, permissions):
    return DraftView(
        id=str(aid), kind=kind, revision=revision, content=doc, permissions=permissions
    )


def snapshot(db, user, aid, revision, content):
    db.execute(
        """INSERT INTO space_agent_revision(org_id,workspace_id,agent_id,revision,content)
           VALUES(%s,%s,%s,%s,%s)""",
        (*scope(user), aid, revision, Jsonb(content.model_dump(mode="json"))),
    )


def advance(db, user, aid, doc):
    new = db.execute(
        """UPDATE space_agent SET name=%s,revision=revision+1,is_default=%s
           WHERE agent_id=%s RETURNING revision""",
        (doc.name, doc.is_default, aid),
    ).fetchone()[0]
    snapshot(db, user, aid, new, doc)
    return new


def move_default(db, user, replacement):
    row = db.execute(
        """SELECT d.agent_id,r.content FROM space_agent d JOIN space_agent_revision r
           USING(org_id,workspace_id,agent_id,revision)
           WHERE d.is_default AND d.agent_id IS DISTINCT FROM %s FOR UPDATE OF d""",
        (replacement,),
    ).fetchone()
    if row:
        previous, raw = row
        advance(
            db, user, previous, AgentContent.model_validate(raw | {"is_default": False})
        )


def create(db, user, body):
    doc = body.new_content()
    validate(body.kind, doc)
    project(doc, shared.options(db, user), {})
    if doc.is_default:
        move_default(db, user, None)
    aid = db.execute(
        """INSERT INTO space_agent(org_id,workspace_id,kind,name,is_default)
           VALUES(%s,%s,%s,%s,%s) RETURNING agent_id""",
        (*scope(user), body.kind, doc.name, doc.is_default),
    ).fetchone()[0]
    snapshot(db, user, aid, 1, doc)
    return {"id": str(aid)}


def draft(db, user, aid):
    kind, revision, doc = current(db, aid)
    return view(aid, kind, revision, doc, project(doc, shared.options(db, user)))


def save(db, user, aid, expected, doc):
    kind, _, previous = current(db, aid, expected, lock=True)
    validate(kind, doc)
    permissions = project(doc, shared.options(db, user), agents._selected(previous))
    if doc.is_default:
        move_default(db, user, aid)
    return view(aid, kind, advance(db, user, aid, doc), doc, permissions)


def preview(db, user, aid, expected):
    kind, revision, doc = current(db, aid, expected)
    if kind == "external":
        from app.connectors.expert import preview as capability_preview

        return dict(revision=revision, capability=capability_preview(db, user.scope, doc.connection, False, True))
    return {
        "revision": revision,
        "instructions": bindings.instructions(doc),
        "permissions": PermissionSummary(modalities=["文本"]),
    }


def history(db, user, aid):
    current(db, aid)
    options = shared.options(db, user)
    result = []
    for version, label, revision, raw, created, disabled, active, count in db.execute(
        """SELECT p.version,p.name,p.source_revision,r.content,p.created_at,p.disabled_at,
                  i.available,space_agent_impact(p.agent_id,p.version)
           FROM space_agent_publication p JOIN space_agent_items i USING(agent_id,version)
           JOIN space_agent_revision r ON (r.agent_id,r.revision)=(p.agent_id,p.source_revision)
           WHERE p.agent_id=%s ORDER BY p.version DESC""",
        (aid,),
    ):
        doc = AgentContent.model_validate(raw)
        permissions = project(doc, options)
        spaces = [
            {"id": str(k), "version": v, "name": name}
            for k, v, name in db.execute(
                """SELECT c.agent_id,c.version,i.summary->>'name' FROM space_candidate c
                   JOIN space_agent_items i USING(agent_id,version)
                   WHERE c.candidate_id=%s AND c.candidate_version=%s AND NOT i.disabled
                   ORDER BY c.agent_id,c.version""",
                (aid, version),
            )
        ]
        result.append(
            {
                "version": version,
                "name": label,
                "source_revision": revision,
                "content": doc,
                "created_at": created,
                "status": "disabled" if disabled else "published",
                "permissions": permissions,
                "unavailable_steps": policy.unavailable_steps(doc, options),
                "available": bool(active and not permissions.unavailable),
                "resource_id": None,
                "impact": {"spaces": spaces, "personal": count},
            }
        )
    return {"releases": result}


def restore(db, user, aid, version, expected):
    kind, _, _ = current(db, aid, expected, lock=True)
    row = db.execute(
        """SELECT r.content FROM space_agent_publication p JOIN space_agent_revision r
           ON (r.agent_id,r.revision)=(p.agent_id,p.source_revision)
           WHERE (p.agent_id,p.version)=(%s,%s)""",
        (aid, version),
    ).fetchone()
    if not row:
        raise shared.missing()
    doc = AgentContent.model_validate(row[0])
    if doc.is_default:
        move_default(db, user, aid)
    return view(
        aid,
        kind,
        advance(db, user, aid, doc),
        doc,
        project(doc, shared.options(db, user)),
    )


def publish(db, user, aid, expected, body):
    kind, revision, doc = current(db, aid, expected, lock=True)
    validate(kind, doc)
    if kind == "external":
        from app.connectors.expert import preview as capability_preview

        capability_preview(db, user.scope, doc.connection, False, True)
    else:
        if not doc.model:
            raise Rejected(409, "model_required", "请绑定本空间已发布的模型版本。")
        row = db.execute(
            """SELECT settings->>'context_limit' FROM space_release WHERE (id,version)=(%s,%s)
               AND status='published' FOR SHARE""",
            (int(doc.model.id), doc.model.version),
        ).fetchone()
        if not row or not row[0] and (doc.tools or doc.skills):
            raise unavailable()
    options = shared.options(db, user)
    permissions = project(doc, options)
    policy.validate_release(doc, options)
    if permissions.unavailable:
        raise unavailable()
    native = {}
    if kind != "external":
        _, native = bindings.binding_material(db, user.scope, doc)
    version = db.execute(
        "SELECT coalesce(max(version),0)+1 FROM space_agent_publication WHERE agent_id=%s",
        (aid,),
    ).fetchone()[0]
    key = (*scope(user), aid, version)
    db.execute(
        """INSERT INTO space_agent_publication(org_id,workspace_id,agent_id,version,source_revision,
             name,model_id,model_version,native_refs) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            *key,
            revision,
            body.name,
            int(doc.model.id) if doc.model else None,
            doc.model.version if doc.model else None,
            Jsonb(native),
        ),
    )
    for item in doc.candidates:
        db.execute(
            "INSERT INTO space_candidate VALUES(%s,%s,%s,%s,%s,%s)",
            (*key, int(item.id), item.version),
        )
    for item in doc.skills:
        db.execute(
            "INSERT INTO space_agent_skill VALUES(%s,%s,%s,%s,%s,%s)",
            (*key, int(item.package_id), item.version),
        )
    if doc.is_default:
        db.execute(
            """INSERT INTO space_agent_default VALUES(%s,%s,%s,%s)
               ON CONFLICT(org_id,workspace_id) DO UPDATE SET agent_id=excluded.agent_id,version=excluded.version""",
            key,
        )
    elif kind == "supervisor":
        db.execute("DELETE FROM space_agent_default WHERE agent_id=%s", (aid,))
    return view(aid, kind, advance(db, user, aid, doc), doc, permissions)


def disable(db, aid, version, *, skill=False):
    if skill:
        query = "UPDATE space_skill SET disabled_at=clock_timestamp() WHERE package_id=%s AND version=%s AND disabled_at IS NULL"
    else:
        query = "UPDATE space_agent_publication SET disabled_at=clock_timestamp() WHERE agent_id=%s AND version=%s AND disabled_at IS NULL"
    if not db.execute(query, (aid, version)).rowcount:
        raise shared.missing()
    return {"status": "disabled"}


def add_skill(db, user, body):
    if not body.text.strip() or "\0" in body.text + body.description:
        raise Rejected(422, "invalid_input", "请输入有效的 Skill 内容。")
    digest = body.fingerprint()
    pid, version = db.execute(
        """INSERT INTO space_skill(org_id,workspace_id,name,version,skill,fingerprint)
           SELECT %s,%s,%s,coalesce(max(version),0)+1,%s,%s FROM space_skill WHERE name=%s
           RETURNING package_id,version""",
        (
            *scope(user),
            body.name,
            Jsonb(body.model_dump(mode="json")),
            bytes.fromhex(digest),
            body.name,
        ),
    ).fetchone()
    return SkillRef(
        package_id=str(pid), version=version, name=body.name, fingerprint=digest
    )
