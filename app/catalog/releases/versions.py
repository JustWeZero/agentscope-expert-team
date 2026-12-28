"""Immutable publications of author-owned drafts, including restoration as a new draft."""

from app.catalog import agents
from app.catalog.agents.options import list_options
from app.catalog.releases import bindings
from app.identity import Rejected
from app.team import policy
from contracts.agents import AgentContent, ConnectionRef, DraftView, Name, PermissionSummary
from contracts.tasks import Wire


class Publish(Wire):
    name: Name


def _current(db, user, agent_id, expected, *, write=True):
    sid = user.scope.scope_id
    if write:
        agents.lock_drafts(db, sid)
    row = agents._load(db, sid, agent_id, lock=write)
    if expected != agents.draft_etag(str(agent_id), row[1]):
        raise Rejected(412, "draft_changed", "草稿已更新，请比较两份内容后再继续。")
    return row


def preview(db, user, agent_id, expected):
    kind, revision, content = _current(db, user, agent_id, expected, write=False)
    if isinstance(content.connection, ConnectionRef):
        from app.connectors.expert import preview as capability_preview

        return dict(
            revision=revision,
            capability=capability_preview(db, user.scope, content.connection, False),
        )
    return dict(
        revision=revision,
        instructions=bindings.instructions(content, use_default=kind != "external"),
        permissions=PermissionSummary(modalities=["文本"]),
    )


def _advance(db, user, agent_id, kind, revision, content, permissions):
    sid = user.scope.scope_id
    if content.is_default:
        agents._move_default(db, sid, agent_id)
    new = agents._advance(db, sid, agent_id, revision, content)
    return DraftView(
        id=str(agent_id),
        kind=kind,
        revision=new,
        content=content,
        permissions=permissions,
    )


def publish(db, user, agent_id, expected, body):
    kind, revision, content = _current(db, user, agent_id, expected)
    if any(item.version is None for item in content.candidates):
        raise Rejected(
            409, "candidate_unpublished", "请先发布候选专家，再选择具体版本。"
        )
    if kind == "external" and content.connection is None:
        raise Rejected(409, "connection_required", "请选择当前可用的外部能力。")
    options = list_options(db, user)
    summary = agents._summarize(*agents._visible(agents._selected(content), options))
    if summary.unavailable:
        raise Rejected(409, "dependency_unavailable", "所选版本已不可用，请重新选择。")
    policy.validate_release(content, options)
    sid = user.scope.scope_id
    version = db.execute(
        "SELECT coalesce(max(version),0)+1 FROM agent_publication WHERE scope_id=%s AND agent_id=%s",
        (sid, agent_id),
    ).fetchone()[0]
    rid = None
    if isinstance(content.connection, ConnectionRef):
        from app.connectors.expert import preview as check_capability

        check_capability(db, user.scope, content.connection, False)
        rid = db.execute(
            "SELECT bind_mcp_expert(%s,%s,%s,NULL)", (sid, agent_id, version)
        ).fetchone()[0]
    elif kind != "external":
        rid = bindings.freeze(db, user.scope, agent_id, version, content).resource_id
    db.execute(
        """INSERT INTO agent_publication(scope_id,agent_id,version,source_revision,name,resource_id)
           VALUES (%s,%s,%s,%s,%s,%s)""",
        (sid, agent_id, version, revision, body.name, rid),
    )
    return _advance(db, user, agent_id, kind, revision, content, summary)


def history(db, user, agent_id):
    sid = user.scope.scope_id
    agents._load(db, sid, agent_id)
    options = list_options(db, user)
    rows = db.execute(
        """SELECT p.version,p.name,p.source_revision,r.content,p.created_at,p.disabled_at,p.resource_id,s.available
           FROM agent_publication p JOIN agent_publication_state s USING(scope_id,agent_id,version)
           JOIN agent_draft_revision r ON (r.scope_id,r.agent_id,r.revision)=
             (p.scope_id,p.agent_id,p.source_revision)
           WHERE p.scope_id=%s AND p.agent_id=%s ORDER BY p.version DESC""",
        (sid, agent_id),
    )
    result = []
    for version, label, revision, raw, date, disabled, rid, active in rows:
        content = AgentContent.model_validate(raw)
        summary = agents._summarize(
            *agents._visible(agents._selected(content), options)
        )
        result.append(
            dict(
                version=version,
                name=label,
                source_revision=revision,
                content=content,
                status="disabled" if disabled else "published",
                created_at=date,
                permissions=summary,
                unavailable_steps=policy.unavailable_steps(content, options),
                available=bool(active and not summary.unavailable),
                resource_id=str(rid) if rid else None,
            )
        )
    return {"releases": result}


def restore(db, user, agent_id, version, expected):
    kind, revision, _ = _current(db, user, agent_id, expected)
    row = db.execute(
        """SELECT r.content FROM agent_publication p
           JOIN agent_draft_revision r ON (r.scope_id,r.agent_id,r.revision)=
             (p.scope_id,p.agent_id,p.source_revision)
           WHERE p.scope_id=%s AND p.agent_id=%s AND p.version=%s""",
        (user.scope.scope_id, agent_id, version),
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到此发布版本。")
    content = AgentContent.model_validate(row[0])
    permissions = agents._project(db, user, content, list_options)
    return _advance(db, user, agent_id, kind, revision, content, permissions)


def disable(db, user, agent_id, version):
    sid = user.scope.scope_id
    agents.lock_drafts(db, sid)
    row = db.execute(
        """SELECT resource_id,disabled_at FROM agent_publication
           WHERE scope_id=%s AND agent_id=%s AND version=%s FOR UPDATE""",
        (sid, agent_id, version),
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到此发布版本。")
    rid, disabled = row
    if not disabled:
        if rid is not None:
            bindings.disable(db, user.scope, rid, version)
        db.execute(
            """UPDATE agent_publication SET disabled_at=clock_timestamp()
               WHERE scope_id=%s AND agent_id=%s AND version=%s""",
            (sid, agent_id, version),
        )
    return {"status": "disabled"}
