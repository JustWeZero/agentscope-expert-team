"""Distribute immutable, authorized expert versions without sharing credentials."""

import json
from hashlib import sha256
from typing import Annotated, Self

from psycopg.errors import NoDataFound
from pydantic import Field, model_validator

from app.access import Preset, allowed, audit
from app.catalog import agents
from app.catalog.agents.options import list_options
from app.identity import Rejected
from contracts.agents import AgentContent, CreateAgent, NativeRef
from contracts.tasks import Id, Version, Wire


class Selection(Wire):
    source_id: Id
    version: Version
    workspace_ids: list[Id] = Field(default_factory=list)
    all_spaces: bool = False
    include_future: bool = False

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.all_spaces == bool(self.workspace_ids) or (
            self.include_future and not self.all_spaces
        ):
            raise ValueError("select specific workspaces or all workspaces")
        if len(set(self.workspace_ids)) != len(self.workspace_ids):
            raise ValueError("duplicate workspace")
        return self


class Apply(Selection):
    fingerprint: Annotated[str, Field(pattern="^[a-f0-9]{64}$")]


class Restriction(Wire):
    blocked: bool


class Copy(Wire):
    version: Version


def _manager(user):
    return allowed(user, "edit", Preset(user.scope.org_id, True))


def _require_manager(user):
    if not _manager(user):
        raise Rejected(403, "forbidden", "仅组织管理员可以分发或撤回预置版本。")


def _space_admin(user):
    workspace = user.spaces[user.scope.workspace_id]
    return workspace.is_admin and workspace.kind != "personal"


def _lock(db, user):
    db.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('preset-distribution:' || %s::text,0))",
        (user.scope.org_id,),
    )


def _workspaces(db, user):
    rows = db.execute(
        """SELECT workspace_id,kind,name FROM workspace
           WHERE org_id=%s AND archived_at IS NULL ORDER BY workspace_id""",
        (user.scope.org_id,),
    )
    return [
        {
            "workspace_id": str(wid),
            "name": name or ("公共空间" if kind == "public" else f"个人空间 #{wid}"),
        }
        for wid, kind, name in rows
    ]


def catalog(db, user):
    manage = _manager(user)
    local = _space_admin(user)
    sources = []
    if manage:
        sources = [
            {"source_id": str(rid), "name": name, "kind": kind, "version": version}
            for rid, version, name, kind in db.execute(
                """SELECT p.agent_id,p.version,r.name,d.kind FROM agent_publication p
                   JOIN agent_draft d USING(scope_id,agent_id)
                   JOIN agent_draft_revision r ON (r.scope_id,r.agent_id,r.revision)=
                       (p.scope_id,p.agent_id,p.source_revision)
                   WHERE p.scope_id=%s AND p.disabled_at IS NULL ORDER BY p.agent_id,p.version DESC""",
                (user.scope.scope_id,),
            )
        ]
    grants = []
    if manage or local:
        grants = [
            {
                "grant_id": str(gid),
                "source_id": str(source),
                "name": name,
                "version": version,
                "all_spaces": all_spaces,
                "include_future": future,
                "workspace_ids": [str(w) for w in ids],
                "restricted": blocked,
                "can_restrict": can,
                "revoked": revoked,
            }
            for gid, source, name, version, all_spaces, future, ids, blocked, can, revoked in db.execute(
                """SELECT grant_id,agent_id,name,version,all_spaces,include_future,workspace_ids,
                          restricted,can_restrict,revoked FROM preset_grants ORDER BY grant_id DESC"""
            )
        ]
    items = [
        {"resource_id": str(rid), "name": name, "kind": kind, "version": version}
        for rid, name, kind, version in db.execute(
            "SELECT resource_id,name,kind,version FROM preset_items ORDER BY resource_id,version DESC"
        )
    ]
    return {
        "manage": manage,
        "local_admin": local,
        "workspaces": _workspaces(db, user) if manage else [],
        "sources": sources,
        "items": items,
        "grants": grants,
    }


def _dependencies(db, user, content, targets, future):
    dependencies = []
    missing = []
    if content.model:
        ref = content.model
        dependencies.append(f"模型 #{ref.id} v{ref.version}，仅限此版本调用")
        if ref.origin != "personal":
            missing.append("当前模型未授予跨空间分发权限。请绑定本人验证发布的模型。")
    if content.connection or content.job_connection:
        missing.append("外部连接的凭据与授权仅限原空间，不能随专家分发。")
    for tool in content.tools:
        dependencies.append(f"工具 {tool.name}")
        if not isinstance(tool, NativeRef):
            missing.append(f"工具 {tool.name} 的 MCP 服务与变量授权仅限原空间。")
    for skill in content.skills:
        dependencies.append(f"Skill {skill.name} v{skill.version}")
        missing.append(f"Skill {skill.name} 的安装和变量授权仅限原空间。")
    for item in content.candidates:
        label = f"必需专家 #{item.id} v{item.version}"
        dependencies.append(label)
        if item.origin != "personal":
            missing.append(f"{label} 未授予再次分发权限。")
            continue
        present = {
            str(row[0])
            for row in db.execute(
                """SELECT target FROM preset_dependencies WHERE source_scope=%s
                   AND agent_id=%s AND version=%s""",
                (user.scope.scope_id, int(item.id), item.version),
            )
        }
        absent = [t["name"] for t in targets if t["workspace_id"] not in present]
        if absent:
            missing.append(f"{label} 尚未在 {'、'.join(absent)} 授权，或已停用。")
        if (
            future
            and not db.execute(
                """SELECT 1 FROM preset_policy WHERE source_scope=%s AND agent_id=%s AND version=%s
               AND include_future AND revoked_at IS NULL""",
                (user.scope.scope_id, int(item.id), item.version),
            ).fetchone()
        ):
            missing.append(f"{label} 尚未覆盖未来空间。")
    return dependencies, missing


def preview(db, user, body, *, write=False):
    _require_manager(user)
    source = (user.scope.scope_id, int(body.source_id), body.version)
    row = db.execute(
        """SELECT p.source_revision,r.content,d.available FROM agent_publication p
           JOIN agent_draft_revision r ON (r.scope_id,r.agent_id,r.revision)=
               (p.scope_id,p.agent_id,p.source_revision)
           LEFT JOIN distributable d ON (d.agent_id,d.version)=(p.agent_id,p.version)
           WHERE (p.scope_id,p.agent_id,p.version)=(%s,%s,%s)"""
        + (" FOR SHARE OF p" if write else ""),
        source,
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "未找到可管理的发布版本。")
    revision, raw, available = row
    selected = set(body.workspace_ids)
    targets = [
        w
        for w in _workspaces(db, user)
        if body.all_spaces or w["workspace_id"] in selected
    ]
    if not targets or (not body.all_spaces and len(targets) != len(selected)):
        raise Rejected(409, "workspace_changed", "工作空间已变更，请重新选择。")
    deps, missing = _dependencies(
        db, user, AgentContent.model_validate(raw), targets, body.include_future
    )
    if not available and not missing:
        missing.append("专家、绑定模型或工具已停用，或来源已失去分发权限。")
    restricted = {
        str(wid)
        for (wid,) in db.execute(
            "SELECT workspace_id FROM preset_restriction WHERE source_scope=%s AND agent_id=%s",
            source[:2],
        )
    }
    for workspace in targets:
        if workspace["workspace_id"] in restricted:
            deps.append(f"{workspace['name']} 保留本地停用限制。")
    withdrawals = db.execute(
        """SELECT count(*) FROM preset_policy WHERE source_scope=%s AND agent_id=%s AND version=%s
            AND revoked_at IS NOT NULL""",
        source,
    ).fetchone()[0]
    snapshot = [
        source,
        revision,
        targets,
        body.all_spaces,
        body.include_future,
        deps,
        missing,
        withdrawals,
    ]
    fingerprint = sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    return {
        "fingerprint": fingerprint,
        "dependencies": deps,
        "missing": missing,
        "targets": targets,
        "eligible": not missing,
    }


def apply(db, user, body):
    _require_manager(user)
    _lock(db, user)
    result = preview(db, user, body, write=True)
    if result["fingerprint"] != body.fingerprint:
        raise Rejected(
            409, "preview_changed", "预览后授权、版本或范围已变化，请重新预览。"
        )
    if not result["eligible"]:
        raise Rejected(409, "dependency_unavailable", "请先补齐预览列出的依赖授权。")
    values = (
        user.scope.scope_id,
        int(body.source_id),
        body.version,
        body.all_spaces,
        body.include_future,
        [int(w["workspace_id"]) for w in result["targets"]],
    )
    existing = db.execute(
        """SELECT grant_id FROM preset_policy WHERE (source_scope,agent_id,version,all_spaces,include_future)=
           (%s,%s,%s,%s,%s) AND (include_future OR workspace_ids=%s::bigint[]) AND revoked_at IS NULL""",
        values,
    ).fetchone()
    if existing:
        return {"grant_id": str(existing[0]), "created": False}
    try:
        gid = db.execute(
            """INSERT INTO preset_policy(org_id,source_scope,agent_id,version,all_spaces,include_future,workspace_ids)
               VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING grant_id""",
            (user.scope.org_id, *values),
        ).fetchone()[0]
    except NoDataFound:
        raise Rejected(409, "preview_changed", "来源已变更，请重新预览。") from None
    audit(db, user, "api", "preset.apply", True, gid, body.version)
    return {"grant_id": str(gid), "created": True}


def revoke(db, user, gid):
    _require_manager(user)
    _lock(db, user)
    row = db.execute(
        "SELECT version,revoked_at FROM preset_policy WHERE grant_id=%s", (gid,)
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "未找到分发记录。")
    if row[1] is None:
        db.execute(
            "UPDATE preset_policy SET revoked_at=clock_timestamp() WHERE grant_id=%s",
            (gid,),
        )
        audit(db, user, "api", "preset.revoke", True, gid, row[0])
    return {"revoked": True}


def restrict(db, user, gid, blocked):
    if not _space_admin(user):
        raise Rejected(403, "forbidden", "仅当前空间管理员可变更本地限制。")
    _lock(db, user)
    row = db.execute(
        """SELECT source_scope,agent_id,version FROM preset_grants
           WHERE grant_id=%s AND can_restrict AND NOT revoked""",
        (gid,),
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "未找到当前空间有效的分发记录。")
    keys = (user.scope.org_id, user.scope.workspace_id, *row[:2])
    if blocked:
        db.execute(
            "INSERT INTO preset_restriction VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            keys,
        )
    else:
        db.execute(
            "DELETE FROM preset_restriction WHERE (org_id,workspace_id,source_scope,agent_id)=(%s,%s,%s,%s)",
            keys,
        )
    audit(db, user, "api", "preset.restrict", True, gid, row[2])
    return {"restricted": blocked}


def copy(db, user, rid, version, key):
    _lock(db, user)
    row = db.execute(
        "SELECT kind,content FROM preset_items WHERE resource_id=%s AND version=%s",
        (rid, version),
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "未找到当前可复制的预置版本。")
    kind, content = row
    body = CreateAgent(kind=kind, **content)
    agent_id = agents.create(db, user, body, key, list_options)
    audit(db, user, "api", "preset.copy", True, rid, version)
    return {"id": agent_id}
