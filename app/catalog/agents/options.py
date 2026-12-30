"""Resolve agent editor choices from the member's live catalog. No credentials in options."""

from app.catalog import agents
from app.gateway.mcp.transport import MCPUnavailable, registered
from app.models.disclosure import UNKNOWN, service_name
from app.models.network import targets
from app.sandbox import variables
from app.skills.packages import Manifest
from contracts.agents import (
    AgentContent,
    AgentItem,
    AgentOptions,
    NativeRef,
    Option,
    PackageSource,
    ResourceRef,
)
from contracts.tools.mcp import SkillRef, ToolRef
from contracts.tools.native import SPECS

_BUILTINS = {
    "ask_user": "询问发起人",
    "start_job": "提交异步作业",
    "read_job": "读取作业结果",
    "start_job_child": "启动持久子调用",
    "read_job_child": "读取子调用结果",
    "yield_execution": "挂起并等待作业",
    "calculate": "计算",
    "current_date": "日期和时区",
    "inbox": "待答问题",
    "history": "对话历史",
    "recall": "读取记忆",
    "instance_history": "实例历史分页",
    "search_memory": "检索记忆",
    "remember": "保存记忆",
    "file_list": "文件列表",
    "file_read": "读取文件",
    "file_search": "检索文件",
    "file_edit": "编辑文件",
    "file_command": "受限命令",
}


def _presets(db):
    return db.execute(
        """SELECT p.agent_id,p.agent_version,p.name,p.model_id,p.model_version,p.context_limit,p.mode,d.model_service
           FROM available_presets() p LEFT JOIN model_disclosure d
             ON (d.resource_id,d.version)=(p.agent_id,p.agent_version)
           ORDER BY p.agent_id,p.agent_version DESC"""
    ).fetchall()


def _distributed(db):
    return db.execute(
        """SELECT resource_id,version,name,kind,builtins,d.provider
           FROM preset_items LEFT JOIN model_disclosure d USING(resource_id,version)
           ORDER BY resource_id,version DESC"""
    )


def list_published(db, user):
    items = [
        AgentItem(
            id=str(agent),
            name=name,
            kind="native",
            origin="preset",
            status="published",
            can_edit=False,
            version=version,
        )
        for agent, version, name, *_ in _presets(db)
    ]
    items.extend(
        AgentItem(
            id=str(agent),
            name=name,
            kind=kind,
            origin="preset",
            status="published",
            can_edit=False,
            version=version,
        )
        for agent, version, name, kind, *_ in _distributed(db)
    )
    items.extend(
        AgentItem(
            id=str(agent_id),
            name=name,
            kind=kind,
            origin="personal",
            status="published",
            can_edit=False,
            version=version,
        )
        for agent_id, version, name, kind in db.execute(
            """SELECT p.agent_id,p.version,r.name,d.kind FROM agent_publication p
               JOIN agent_draft d USING(scope_id,agent_id)
               JOIN agent_draft_revision r ON (r.scope_id,r.agent_id,r.revision)=
                    (p.scope_id,p.agent_id,p.source_revision)
               WHERE p.scope_id=%s AND p.disabled_at IS NULL ORDER BY p.agent_id,p.version DESC""",
            (user.scope.scope_id,),
        )
    )
    from app.catalog import shared

    if shared.enabled(db, user):
        items.extend(
            shared.publication(row) for row in shared.rows(db) if row["available"]
        )
    return items


def _published_candidates(db, user, result):
    for rid, version, name, kind, builtins, provider in _distributed(db):
        if kind == "native":
            content = AgentContent(name=name, tools=builtins)
            ref = ResourceRef(origin="preset", id=str(rid), version=version)
            option = agents.candidate_option(ref, name, kind, content, result)
            option.external_targets.append(service_name(provider, None) or UNKNOWN)
            if "文本" not in option.modalities:
                option.modalities.append("文本")
            result.candidates.append(option)
    rows = db.execute(
        """SELECT p.agent_id,p.version,d.kind,r.content FROM agent_publication p
           JOIN agent_draft d USING(scope_id,agent_id)
           JOIN agent_publication_state s USING(scope_id,agent_id,version)
           JOIN agent_draft_revision r ON (r.scope_id,r.agent_id,r.revision)=
               (p.scope_id,p.agent_id,p.source_revision)
           WHERE p.scope_id=%s AND d.kind<>'supervisor' AND s.available
           ORDER BY p.agent_id,p.version DESC""",
        (user.scope.scope_id,),
    )
    for agent_id, version, kind, raw in rows:
        content = AgentContent.model_validate(raw)
        _, missing = agents._visible(agents._selected(content), result)
        if not missing:
            ref = ResourceRef(origin="personal", id=str(agent_id), version=version)
            result.candidates.append(
                agents.candidate_option(ref, content.name, kind, content, result)
            )


def _models(db, user):
    scope = user.scope
    personal = user.spaces[scope.workspace_id].kind == "personal"
    if personal:
        rows = db.execute(
            """SELECT id,version,provider,model,base FROM model_release
               WHERE status='published' AND scope_id=%s ORDER BY provider,model,version DESC""",
            (scope.scope_id,),
        )
    else:
        rows = db.execute(
            """SELECT id,version,settings->>'provider',settings->>'model',base FROM space_release
               WHERE status='published' AND org_id=%s AND workspace_id=%s
               ORDER BY asset_id,version DESC""",
            (scope.org_id, scope.workspace_id),
        )
    approved = targets()
    for rid, ver, provider, model, base in rows:
        target = approved.get(provider)
        if target and target.base == base:
            yield Option[ResourceRef](
                ref=ResourceRef(
                    origin="personal" if personal else "shared",
                    id=str(rid),
                    version=ver,
                ),
                label=f"{target.label} · {model}",
                modalities=["文本"],
                external_targets=[service_name(provider, model) or UNKNOWN],
            )


def _builtin(name):
    writes = {
        "start_job": ["已绑定的 MCP 作业"],
        "start_job_child": ["子调用的 MCP 作业"],
        "remember": ["本人的专家记忆"],
        "file_edit": ["本任务的文件版本"],
        "ask_user": ["本任务的待答问题"],
    }
    return Option[NativeRef | ToolRef](
        ref=NativeRef(name=name),
        label=_BUILTINS[name],
        writable_objects=writes.get(name, []),
        recipients=["任务发起人"] if name == "ask_user" else [],
        modalities=["文本文件"] if name.startswith("file_") else ["文本"],
    )


def _grants(db, user):
    variables.bind(db, user.scope)
    rows = db.execute(
        """WITH effective AS (
               SELECT DISTINCT ON (name) variable_id,name FROM runtime_variable
               WHERE org_id=%s AND (owner_id IS NULL OR (owner_id=%s AND workspace_id=%s))
               ORDER BY name, owner_id NULLS LAST
           )
           SELECT v.name, g.host FROM effective v
           LEFT JOIN runtime_variable_grant g ON g.variable_id=v.variable_id AND g.workspace_id=%s
           """,
        (
            user.scope.org_id,
            user.scope.principal_id,
            user.scope.workspace_id,
            user.scope.workspace_id,
        ),
    )
    by_name = {}
    for name, host in rows:
        by_name.setdefault(name, set()).add(host)
    return by_name


def _packages(db, user, result):
    db.execute("SELECT sync_public_capabilities()")
    active = {
        (package, version, name, fingerprint): ResourceRef(
            origin="personal", id=str(source), version=revision
        )
        for package, version, name, source, revision, fingerprint in db.execute(
            "SELECT package_id,version,name,source_id,source_version,fingerprint FROM agent_mcp_operations"
        )
    }
    rows = db.execute(
        """SELECT r.package_id,r.version,r.manifest,p.publisher_scope_id
           FROM capability_package p JOIN capability_release r USING(scope_id,package_id)
           WHERE p.scope_id=%s AND p.enabled AND p.removed_at IS NULL
             AND r.version=p.active_version AND NOT r.drifted ORDER BY r.package_id""",
        (user.scope.scope_id,),
    )
    grants = None
    for package_id, version, data, publisher in rows:
        package = Manifest.model_validate(data)
        label_prefix = f"空间共享 · {package.name} #{package_id}" if publisher else package.name
        fields = {"package_id": str(package_id), "version": version}
        for skill in package.skills:
            result.skills.append(
                Option[SkillRef](
                    ref=SkillRef(
                        **fields, name=skill.name, fingerprint=skill.fingerprint()
                    ),
                    label=f"{label_prefix} · {skill.name}",
                    modalities=["文本"],
                )
            )
        if not package.tools:
            continue
        try:
            destination = registered(package.endpoint)
        except MCPUnavailable:
            continue
        if package.credential_variable:
            if grants is None:
                grants = _grants(db, user)
            if destination.host not in grants.get(package.credential_variable, ()):
                continue
        for tool in package.tools:
            fingerprint = tool.spec.fingerprint()
            source = active.get((package_id, version, tool.spec.name, fingerprint))
            if not source:
                continue
            package_source = PackageSource(
                origin="shared" if publisher else "personal",
                workspace_id=str(user.scope.workspace_id), package_name=package.name,
                tool=tool.spec.name, **fields,
            )
            label = package_source.label
            targets = [f"MCP · {destination.host}"]
            result.connections.append(
                Option[ResourceRef](
                    ref=source,
                    package_source=package_source,
                    label=label,
                    modalities=["文本"],
                    external_targets=targets,
                    recipients=[label],
                )
            )
            result.tools.append(
                Option[NativeRef | ToolRef](
                    ref=ToolRef(**fields, name=tool.spec.name, fingerprint=fingerprint),
                    package_source=package_source,
                    label=label,
                    modalities=["文本"],
                    external_targets=targets,
                )
            )


def list_options(db, user):
    result = AgentOptions(
        models=list(_models(db, user)), tools=[_builtin(name) for name in SPECS]
    )
    seen = set()
    for agent, version, name, model, source, limit, mode, label in _presets(db):
        service = [label or UNKNOWN] if mode == "live" else []
        result.candidates.append(
            Option[ResourceRef](
                ref=ResourceRef(origin="preset", id=str(agent), version=version),
                label=name,
                kind="native",
                modalities=["文本"],
                recipients=[name],
                external_targets=service,
            )
        )
        if (model, source) in seen or not limit:
            continue
        seen.add((model, source))
        result.models.append(
            Option[ResourceRef](
                ref=ResourceRef(origin="preset", id=str(model), version=source),
                label=f"{name} · 预置模型",
                modalities=["文本"],
                external_targets=service,
            )
        )
    _packages(db, user, result)
    from app.connectors import catalog, mcp

    if db.execute("SELECT to_regclass('mcp_publication') IS NOT NULL").fetchone()[0]:
        result.connections.extend(catalog.options(db, user.scope))
        result.connections.extend(mcp.options(db, user.scope))
    from app.catalog import shared

    if shared.enabled(db, user):
        shared.additions(db, result, shared.rows(db))
    _published_candidates(db, user, result)
    return result
