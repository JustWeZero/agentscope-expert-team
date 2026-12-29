"""Bind a private draft to the existing scoped execution ledger."""

from hashlib import sha256

from psycopg.errors import NoDataFound
from psycopg.types.json import Jsonb

from app.catalog import space_models
from app.catalog.presets import SYSTEM, Expert
from app.identity import Rejected
from app.models import releases
from app.storage import Scope
from app.tools import capabilities, discovery, native
from contracts.agents import AgentContent, NativeRef
from contracts.models import Blocked


def _signature(db, scope, model):
    if model.origin == "preset":
        return None
    if model.origin == "personal":
        gateway, route = releases.published(db, scope, int(model.id), model.version)
    else:
        row = space_models.lookup(db, int(model.id), model.version)
        if row["status"] != "published":
            raise Blocked("model_disabled")
        row["sealed"] = space_models.secret(db, int(model.id))
        gateway, route = space_models.connection(row, scope)
    return gateway.broker.signature(route)


def instructions(definition, *, use_default=True):
    parts = [
        definition.responsibilities,
        definition.instructions,
        definition.input_description,
        definition.output_description,
    ]
    return "\n\n".join(text for text in parts if text.strip()) or (
        SYSTEM if use_default else ""
    )


def _expert(definition, digest, resource, version, binding, model, model_version):
    return Expert(
        resource,
        version,
        binding,
        model,
        model_version,
        definition.name,
        instructions=instructions(definition),
        responsibilities=definition.responsibilities,
        input_description=definition.input_description,
        output_description=definition.output_description,
        max_output_tokens=definition.limits.max_output_tokens,
        definition_hash=digest,
    )


def binding_material(db, scope: Scope, definition: AgentContent):
    if definition.model is None:
        raise Rejected(409, "model_required", "请先选择已发布的模型版本。")
    names = {tool.name for tool in definition.tools if isinstance(tool, NativeRef)}
    if definition.job_connection or names.intersection({"start_job", "read_job", "start_job_child", "read_job_child"}):
        from app.connectors import catalog

        if not definition.job_connection or not {"start_job", "read_job"} <= names:
            raise Rejected(409, "job_binding", "请绑定支持查询的 MCP 连接，同时选择提交和读取作业工具。")
        if len(names.intersection({"start_job_child", "read_job_child"})) == 1:
            raise Rejected(409, "job_binding", "请同时启用启动和读取子调用工具。")
        ref = definition.job_connection
        draft, report = catalog.resolve(db, scope, ref)
        if "card" in report or not any(c["tool"] == ref.tool and c.get("query") for c in draft["capabilities"]):
            raise Rejected(409, "job_binding", "请选择已绑定状态查询的 MCP 作业工具。")
    builtins = {}
    try:
        signature = _signature(db, scope, definition.model)
        for tool in definition.tools:
            if isinstance(tool, NativeRef):
                builtins[tool.name] = native.fingerprint(tool.name).hex()
            elif tool.name == discovery.NAME:
                raise capabilities.CapabilityDenied
        for ref in definition.skills:
            capabilities.skill(db, scope, ref)
            if db.execute("SELECT to_regclass('public.space_skill')").fetchone()[0]:
                db.execute(
                    "SELECT pin_space_skill(%s,%s,%s)",
                    (int(ref.package_id), ref.version, ref.fingerprint),
                )
    except (capabilities.CapabilityDenied, Blocked, NoDataFound):
        raise Rejected(
            409,
            "dependency_unavailable",
            "模型、工具或 Skill 版本已不可用，请刷新后重新选择。",
        ) from None
    return signature, builtins


def freeze(
    db, scope: Scope, draft_id: int, version: int, definition: AgentContent
) -> Expert:
    """Run before advancing the locked draft head, inside the publication transaction."""
    signature, builtins = binding_material(db, scope, definition)
    try:
        row = db.execute(
            "SELECT * FROM freeze_agent_binding(%s,%s,%s,%s,%s,%s)",
            (
                scope.scope_id,
                int(draft_id),
                version,
                Jsonb(definition.model_dump(mode="json")),
                signature,
                Jsonb(builtins),
            ),
        ).fetchone()
    except NoDataFound:
        raise Rejected(
            409,
            "dependency_unavailable",
            "模型、工具或 Skill 版本已不可用，请刷新后重新选择。",
        ) from None
    resource, binding, model, model_version, digest = row
    return _expert(definition, digest, resource, version, binding, model, model_version)


def disable(db, scope: Scope, resource_id: int, version: int) -> bool:
    return db.execute(
        "SELECT disable_agent_binding(%s,%s,%s)",
        (scope.scope_id, int(resource_id), version),
    ).fetchone()[0]


def restore(db, scope: Scope, expert: Expert) -> Expert:
    """Read only this published snapshot, even if the editable draft has advanced."""
    row = db.execute(
        """SELECT definition,native_refs,available FROM frozen_agent
           WHERE (scope_id,resource_id,version)=(%s,%s,%s)""",
        (scope.scope_id, expert.resource_id, expert.version),
    ).fetchone()
    if row is None:
        raise Blocked("definition_changed")
    content, native_refs, available = row
    if not available:
        raise Blocked("binding_revoked")
    definition = AgentContent.model_validate_json(content)
    expected = {
        tool.name: native.fingerprint(tool.name).hex()
        for tool in definition.tools
        if isinstance(tool, NativeRef)
    }
    if native_refs != expected:
        raise Blocked("definition_changed")
    return _expert(
        definition,
        sha256(content.encode()).digest(),
        expert.resource_id,
        expert.version,
        expert.binding_ref,
        expert.model_id,
        expert.model_version,
    )
