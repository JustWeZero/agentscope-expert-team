"""Freeze, admit and manage trials using the scoped task engine."""

import json
from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID

from psycopg.errors import NoDataFound
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import Field

from app.catalog import agents
from app.catalog.agents.options import list_options
from app.catalog.releases.bindings import binding_material
from app.identity import Rejected
from app.tasks import commands, queries
from contracts.agents import AgentContent, NativeRef, PermissionSummary
from contracts.tasks import Cancel, Id, Message, Reply, Submit, Version, Wire

Mode = Literal["simulate", "live"]
PlanId = Annotated[str, Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")]


class Plan(Wire):
    agent_id: Id
    revision: Version
    mode: Mode
    message: Message
    trial_id: Id | None = None
    read_only: bool = False


class Start(Wire):
    plan_id: PlanId
    message: Message


class Stop(Cancel):
    root_id: Id


@dataclass(frozen=True)
class Approval:
    content: AgentContent
    signature: bytes | None
    builtins: dict[str, str]
    permissions: PermissionSummary
    fields: tuple[str, ...]
    fingerprint: bytes
    capability: dict | None = None
    delegated: tuple[dict, ...] = ()


def _hash(value) -> bytes:
    return sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).digest()


def _authorize(
    db, auth, user, agent: int, revision: int, mode: Mode, read_only: bool
) -> Approval:
    from app.catalog import shared
    from app.catalog.shared import editor

    workspace = (
        shared.enabled(auth, user)
        and auth.execute(
            "SELECT 1 FROM space_agent WHERE agent_id=%s", (agent,)
        ).fetchone()
        is not None
    )
    if workspace:
        shared.require(auth, user, True)
        kind, head, content = editor.current(auth, agent)
        editor.validate(kind, content)
    else:
        kind, head, content = agents._load(auth, user.scope.scope_id, agent)
    if head != revision:
        raise Rejected(409, "trial_stale", "草稿已变化，请按新版本另开试跑。")
    if workspace:
        from app.access import audit

        if not db.execute(
            "SELECT prepare_space_trial(%s,%s)", (agent, revision)
        ).fetchone()[0]:
            raise Rejected(409, "trial_stale", "共享草稿已变化，请重新核对权限。")
        audit(auth, user, "api", "space_agent.trial", True, agent, revision)
    if kind == "external":
        from app.connectors.expert import preview

        cap = preview(auth, user.scope, content.connection, read_only and mode == "live", workspace)
        summary = PermissionSummary(modalities=["文本"])
        fields = ()
        if mode == "live":
            summary.external_targets = [cap["endpoint"]]
            summary.recipients = [cap["subject"]]
            summary.writable_objects = [] if cap["read_only"] else [cap["tool"]]
            fields = tuple(cap["fields"])
        return Approval(content, None, {}, summary, fields, _hash([cap, mode, read_only]), cap)
    if kind == "supervisor":
        if mode != "live" or any(c.version is None for c in content.candidates):
            raise Rejected(409, "trial_kind_unavailable", "主管真实试跑需要已发布的候选版本。")
        shared.activate(auth, user)
    effective = AgentContent.model_validate(
        auth.execute(
            "SELECT trial_effective_definition(%s,%s)",
            (Jsonb(content.model_dump(mode="json")), mode),
        ).fetchone()[0]
    )
    if effective.model is None:
        raise Rejected(409, "model_required", "请选择当前可用的模型版本。")
    supported_modes = ["live"] if mode == "live" else ["live", "controlled"]
    if (
        effective.model.origin == "preset"
        and not auth.execute(
            """SELECT 1 FROM available_presets() WHERE (model_id,model_version)=(%s,%s)
               AND mode=ANY(%s) LIMIT 1""",
            (int(effective.model.id), effective.model.version, supported_modes),
        ).fetchone()
    ):
        raise Rejected(
            409, "dependency_unavailable", "所选预置模型不支持本次试跑方式。"
        )
    options = shared.options(auth, user) if workspace else list_options(auth, user)
    visible, unavailable = agents._visible(agents._selected(effective), options)
    if unavailable:
        raise Rejected(409, "dependency_unavailable", "所选依赖已不可用，请重新选择。")
    delegated = ()
    if kind == "supervisor":
        from app.conversations import _delegated
        from app.team.policy import validate_release

        validate_release(effective, options)
        delegated = tuple(_delegated(auth, user.scope, effective, visible, read_only))
        if any(item.kind == "native" and item.tool_names for item in visible):
            raise Rejected(409, "trial_kind_unavailable", "主管试跑请选择不带工具的原生候选，避免访问正式实例数据。")
    visible = [
        item.model_copy(update={"writable_objects": ["本次试跑的独立记忆"]})
        if isinstance(item.ref, NativeRef) and item.ref.name == "remember"
        else item
        for item in visible
    ]
    if read_only:
        from app.gateway.policy import preview_options

        visible = preview_options(visible)
    summary = agents._summarize(visible, unavailable)
    fields = (
        "instructions",
        "message",
        "trial_history",
        "permitted_tool_definitions",
        "tool_results",
    )
    if any("MCP · " in value for value in summary.external_targets):
        fields = (*fields, "authorized_mcp_arguments")
    signature, builtins = binding_material(auth, user.scope, effective)
    approvals = [item.model_dump(mode="json") for item in visible]
    fingerprint = _hash(
        {
            "mode": mode,
            **({"read_only": True} if read_only else {}),
            "approvals": approvals,
            "delegated": delegated,
            "fields": fields,
            "signature": signature.hex() if signature else None,
            "builtins": builtins,
        }
    )
    return Approval(content, signature, builtins, summary, fields, fingerprint, delegated=delegated)


def _index(db, scope_id: int, trial_id: int):
    with db.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            """SELECT i.*,g.root_id IS NOT NULL AS read_only FROM agent_trial_index i
               LEFT JOIN read_only_goal g USING(scope_id,root_id) WHERE (scope_id,trial_id)=(%s,%s)""",
            (scope_id, trial_id),
        ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到此试跑，请检查当前空间。")
    return row


def _bind_context(db, trial_id: int) -> None:
    db.execute("SELECT set_config('app.trial_id',%s,true)", (str(trial_id),))


def _item(row):
    return {
        "origin": row["origin"],
        "id": str(row["trial_id"]),
        "conversation_id": str(row["conversation_id"]),
        "root_id": str(row["root_id"]),
        "agent_id": str(row["agent_id"]),
        "revision": row["draft_revision"],
        "mode": row["mode"],
        "status": row["state"],
        "permissions": row["permissions"],
        "read_only": row["read_only"],
        "created_at": row["created_at"],
        "hidden_at": row["hidden_at"],
    }


def _receipt(run, root_id: int):
    return {
        "id": str(run["trial_id"]),
        "conversation_id": str(run["conversation_id"]),
        "root_id": str(root_id),
        "agent_id": str(run["agent_id"]),
        "revision": run["draft_revision"],
        "mode": run["mode"],
    }


def list_trials(db, scope_id: int, include_hidden: bool):
    with db.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """SELECT i.*,g.root_id IS NOT NULL AS read_only FROM agent_trial_index i
               LEFT JOIN read_only_goal g USING(scope_id,root_id) WHERE scope_id=%s AND (%s OR hidden_at IS NULL)
               ORDER BY trial_id DESC LIMIT 100""",
            (scope_id, include_hidden),
        ).fetchall()
    return {"items": [_item(row) for row in rows]}


def plan(db, auth, user, body: Plan):
    scope_id = user.scope.scope_id
    agent = int(body.agent_id)
    read_only = body.mode == "simulate" or body.read_only
    existing = int(body.trial_id) if body.trial_id else None
    if existing is not None:
        run = _index(db, scope_id, existing)
        if (
            run["agent_id"],
            run["draft_revision"],
            run["mode"],
            run["read_only"] or body.mode == "simulate",
        ) != (
            agent,
            body.revision,
            body.mode,
            read_only,
        ):
            raise Rejected(
                409, "trial_stale", "试跑必须沿用原草稿版本、执行方式和只读限制。"
            )
    approval = _authorize(db, auth, user, agent, body.revision, body.mode, read_only)
    if existing and approval.capability:
        raise Rejected(409, "unsupported_action", "单项工具不支持续聊，请另开试跑。")
    plan_id, expires = db.execute(
        """INSERT INTO agent_trial_plan(scope_id,trial_id,agent_id,draft_revision,mode,input_hash,approval_hash,read_only)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING plan_id,expires_at""",
        (
            scope_id,
            existing,
            agent,
            body.revision,
            body.mode,
            _hash(body.message),
            approval.fingerprint,
            read_only,
        ),
    ).fetchone()
    return {
        "plan_id": str(plan_id),
        "agent_id": body.agent_id,
        "revision": body.revision,
        "mode": body.mode,
        "read_only": read_only,
        "expires_at": expires,
        "permissions": approval.permissions,
        "external_fields": approval.fields,
        **({"delegated": approval.delegated} if approval.delegated else {}),
        **({"capability": approval.capability} if approval.capability else {}),
    }


def _start_new(
    db, scope_id: int, agent: int, revision: int, mode: Mode, approval: Approval
):
    trial_id, namespace = db.execute(
        """INSERT INTO agent_trial(scope_id,agent_id,draft_revision,mode,permissions)
           VALUES (%s,%s,%s,%s,%s) RETURNING trial_id,namespace""",
        (
            scope_id,
            agent,
            revision,
            mode,
            Jsonb(approval.permissions.model_dump(mode="json")),
        ),
    ).fetchone()
    _bind_context(db, trial_id)
    try:
        if approval.capability:
            frozen = db.execute(
                "SELECT bind_mcp_expert(%s,%s,1,%s)", (scope_id, agent, trial_id)
            ).fetchone()
        else:
            frozen = db.execute(
                "SELECT expert_id FROM freeze_trial_binding(%s,%s,%s,%s,%s,%s)",
                (
                    scope_id,
                    agent,
                    trial_id,
                    Jsonb(approval.content.model_dump(mode="json")),
                    approval.signature,
                    Jsonb(approval.builtins),
                ),
            ).fetchone()
    except NoDataFound:
        frozen = None
    if not frozen:
        raise Rejected(
            409, "dependency_unavailable", "草稿或依赖已变化，请重新制定试跑计划。"
        )
    conversation = db.execute(
        "INSERT INTO conversation(scope_id,trial_id) VALUES (%s,%s) RETURNING conversation_id",
        (scope_id, trial_id),
    ).fetchone()[0]
    return trial_id, namespace, frozen[0], conversation


def _continue(db, scope_id: int, trial_id: int):
    run = _index(db, scope_id, trial_id)
    _bind_context(db, trial_id)
    if not db.execute(
        "SELECT lock_trial_draft(%s,%s)", (scope_id, trial_id)
    ).fetchone()[0]:
        raise Rejected(409, "trial_stale", "草稿已变化，请按新版本另开试跑。")
    namespace, resource = db.execute(
        """SELECT t.namespace,r.resource_id FROM agent_trial t JOIN resource r USING(scope_id,trial_id)
           WHERE (t.scope_id,t.trial_id)=(%s,%s)""",
        (scope_id, trial_id),
    ).fetchone()
    return trial_id, namespace, resource, run["conversation_id"]


def start(
    db, auth, user, body: Start, key: str, *, admission_open: bool, trial_id: int | None
):
    scope_id = user.scope.scope_id
    request_hash = _hash({"trial": trial_id, **body.model_dump(mode="json")})
    key_hash = sha256(key.encode("ascii")).digest()
    db.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('agent-trials:' || %s::text,0))",
        (scope_id,),
    )
    saved = db.execute(
        "SELECT request_hash,trial_id,root_id FROM agent_trial_receipt WHERE (scope_id,key_hash)=(%s,%s)",
        (scope_id, key_hash),
    ).fetchone()
    if saved:
        digest, previous_trial, root = saved
        if digest != request_hash:
            raise Rejected(409, "idempotency_conflict", "消息键已用于其他试跑请求。")
        return _receipt(_index(db, scope_id, previous_trial), root)
    if not admission_open:
        raise Rejected(409, "admission_closed", "任务准入已关闭，请联系部署方。")

    plan_id = UUID(body.plan_id)
    row = db.execute(
        """SELECT p.trial_id,p.agent_id,p.draft_revision,p.mode,p.input_hash,p.approval_hash,p.expires_at,p.read_only,
                  EXISTS (SELECT FROM agent_trial_receipt r WHERE (r.scope_id,r.plan_id)=(p.scope_id,p.plan_id))
           FROM agent_trial_plan p WHERE (p.scope_id,p.plan_id)=(%s,%s) FOR UPDATE OF p""",
        (scope_id, plan_id),
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到此计划，请重新核对试跑权限。")
    (
        target,
        agent,
        revision,
        mode,
        planned_input,
        fingerprint,
        expires,
        read_only,
        consumed,
    ) = row
    if consumed:
        raise Rejected(409, "plan_consumed", "此试跑计划已使用，请重新制定。")
    if target != trial_id or planned_input != _hash(body.message):
        raise Rejected(
            409, "permissions_changed", "试跑输入或目标已变化，请重新核对权限。"
        )
    _check_expiry(db, expires)
    approval = _authorize(db, auth, user, agent, revision, mode, read_only)
    if approval.fingerprint != fingerprint:
        raise Rejected(409, "permissions_changed", "试跑权限已变化，请重新核对。")
    if trial_id is None:
        run_id, namespace, resource, conversation = _start_new(
            db, scope_id, agent, revision, mode, approval
        )
    else:
        run_id, namespace, resource, conversation = _continue(db, scope_id, trial_id)

    receipt = commands.submit(
        db,
        scope_id,
        Submit(
            command="submit",
            resource_id=str(resource),
            version=1,
            message=body.message,
            conversation_id=str(conversation),
        ),
        f"trial:{namespace.hex}:{key}",
        True,
    )
    if read_only or mode == "simulate":
        from app.team.permissions import restrict

        restrict(db, scope_id, int(receipt.root_id))
    _check_expiry(db, expires)
    db.execute(
        """INSERT INTO agent_trial_receipt(scope_id,key_hash,request_hash,plan_id,trial_id,root_id)
           VALUES (%s,%s,%s,%s,%s,%s)""",
        (scope_id, key_hash, request_hash, plan_id, run_id, int(receipt.root_id)),
    )
    return _receipt(_index(db, scope_id, run_id), int(receipt.root_id))


def _check_expiry(db, expires):
    if not db.execute("SELECT clock_timestamp()<%s", (expires,)).fetchone()[0]:
        raise Rejected(409, "plan_expired", "试跑计划已过期，请重新核对权限。")


def detail(db, scope_id: int, trial_id: int):
    run = _index(db, scope_id, trial_id)
    _bind_context(db, trial_id)
    return {
        "trial": _item(run),
        "snapshot": queries.conversation(db, scope_id, run["conversation_id"]),
    }


def _root(db, scope_id: int, trial_id: int, root_id: int | None):
    run = _index(db, scope_id, trial_id)
    _bind_context(db, trial_id)
    root = root_id if root_id is not None else run["root_id"]
    if not db.execute(
        "SELECT 1 FROM root_task WHERE (scope_id,conversation_id,root_id)=(%s,%s,%s)",
        (scope_id, run["conversation_id"], root),
    ).fetchone():
        raise Rejected(404, "not_found", "任务不属于此试跑。")
    return root


def events(
    db, scope_id: int, trial_id: int, root_id: int | None, after: int, limit: int
):
    root = _root(db, scope_id, trial_id, root_id)
    return queries.events(db, scope_id, root, after, limit)


def stop(db, scope_id: int, trial_id: int, body: Stop, key: str):
    root = _root(db, scope_id, trial_id, int(body.root_id))
    (namespace,) = db.execute(
        "SELECT namespace FROM agent_trial WHERE (scope_id,trial_id)=(%s,%s)",
        (scope_id, trial_id),
    ).fetchone()
    return commands.cancel(
        db,
        scope_id,
        root,
        Cancel.model_validate(body.model_dump(exclude={"root_id"})),
        f"trial:{namespace.hex}:{key}",
    )


def reply(db, scope_id: int, trial_id: int, body: Reply, key: str):
    root = _root(db, scope_id, trial_id, int(body.root_id))
    (namespace,) = db.execute(
        "SELECT namespace FROM agent_trial WHERE (scope_id,trial_id)=(%s,%s)",
        (scope_id, trial_id),
    ).fetchone()
    return commands.reply(db, scope_id, root, body, f"trial:{namespace.hex}:{key}")


def clear(db, scope_id: int, trial_id: int):
    _index(db, scope_id, trial_id)
    db.execute(
        "UPDATE agent_trial SET hidden_at=clock_timestamp() WHERE (scope_id,trial_id)=(%s,%s) AND hidden_at IS NULL",
        (scope_id, trial_id),
    )
