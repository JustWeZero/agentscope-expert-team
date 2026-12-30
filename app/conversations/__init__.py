"""Resolve the published target and its current effective permissions."""

import json
from hashlib import sha256

from app.catalog import agents
from app.catalog.agents.options import list_options
from app.identity import Rejected
from app.models.disclosure import PREFIX, UNKNOWN, service_name
from app.models.modalities import supports_images
from contracts.agents import AgentContent, PermissionSummary
from contracts.tasks import InstanceSelection, Selection

from . import files


def fingerprint(selection, permissions, images):
    reference = selection.model_dump(mode="json")
    if selection.instance is None:
        reference.pop("instance")
    if not selection.read_only:
        reference.pop("read_only")
    encoded = json.dumps(
        [reference, permissions, images],
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return sha256(encoded).hexdigest()


def _delegated(auth, scope, content, visible, read_only):
    from app.connectors.expert import preview as capability_preview
    from contracts.agents import ConnectionRef

    candidates = {item.ref for item in visible if item.kind == "external"}
    if not candidates or not content.team or content.team.mode != "autonomous":
        return []
    rows = auth.execute(
        """SELECT origin,agent_id,version,content->'connection' FROM chat_target
           WHERE scope_id=%s AND kind='external'""", (scope.scope_id,)
    )
    refs = {(origin,str(aid),version): raw for origin, aid, version, raw in rows}
    result = []
    for candidate in content.candidates:
        if candidate not in candidates:
            continue
        raw = refs.get((candidate.origin, candidate.id, candidate.version))
        if not raw:
            raise Rejected(409, "release_revoked", "候选专家已不可用。")
        connection = ConnectionRef.model_validate(raw)
        steps = [s for s in content.team.steps if s.candidate == candidate
                 and (s.allowed_tools is None or connection.tool in s.allowed_tools)]
        if content.team.steps and not steps:
            continue
        cap = capability_preview(auth, scope, connection, False)
        if not cap["read_only"] and (read_only or steps and all(s.read_only for s in steps)):
            continue
        if cap.get("protocol") == "A2A" and not any("files" in s.input_fields for s in steps):
            cap["fields"] = [f for f in cap["fields"] if f != "files"]
        label = next(item.label for item in visible if item.ref == candidate)
        result.append(cap | {"candidate": candidate.model_dump(mode="json"), "name": label})
    return result


def targets(auth, user, selected=None):
    from app.catalog import shared

    if selected is None:
        shared.activate(auth, user)
    sid = user.scope.scope_id
    where, params = "", [sid]
    if selected is not None:
        where = " AND resource_id=%s AND version=%s"
        params.extend((int(selected.resource_id), selected.version))
    rows = auth.execute(
        """SELECT resource_id,version,name,kind,preferred,context_limit,content,builtins,origin,agent_id,
                  d.mode,d.model_service,d.provider,d.model,d.tool_refs,d.native_tools,d.has_read_tools
           FROM chat_target LEFT JOIN model_disclosure d USING(scope_id,resource_id,version)
           WHERE scope_id=%s"""
        + where
        + " ORDER BY origin='personal' DESC,resource_id,version DESC",
        params,
    ).fetchall()
    options = None
    items = []
    for (
        rid,
        version,
        name,
        kind,
        preferred,
        limit,
        raw,
        builtins,
        origin,
        agent_id,
        model_mode,
        service,
        provider,
        model,
        tool_refs,
        native_tools,
        read_tools,
    ) in rows:
        summary = PermissionSummary(modalities=["文本"])
        has_tools = bool(read_tools)
        delegated = []
        if not raw and builtins is None:
            builtins = (tool_refs or []) + [{"name": tool} for tool in native_tools or []]
        if raw or builtins:
            content = AgentContent.model_validate(
                raw or {"name": name, "tools": builtins}
            )
            has_tools |= bool(content.tools)
            if options is None:
                options = list_options(auth, user)
            visible, unavailable = agents._visible(agents._selected(content), options)
            if getattr(selected, "read_only", False):
                from app.gateway.policy import preview_options

                visible = preview_options(visible)
                has_tools = bool(read_tools) or any(item.ref in content.tools for item in visible)
            if unavailable:
                continue
            if selected is not None and kind == "supervisor":
                delegated = _delegated(auth, user.scope, content, visible, getattr(selected, "read_only", False))
                visible = [item for item in visible if item.kind != "external" or any(
                    entry["candidate"] == item.ref.model_dump(mode="json") for entry in delegated
                )]
            summary = agents._summarize(visible, unavailable)
        if kind != "external" and model_mode not in ("controlled", "deterministic"):
            service = service or service_name(provider, model) or UNKNOWN
            if service not in summary.external_targets:
                summary.external_targets.insert(0, service)
        services = [
            s for s in summary.external_targets
            if kind != "external" and (s.startswith(PREFIX) or s == UNKNOWN)
        ]
        tools = [s for s in summary.external_targets if s not in services]
        summary.recipients = list(dict.fromkeys([*services, *summary.recipients]))
        images = supports_images(auth, sid, rid, version)
        if images:
            summary.modalities.append("图像")
        items.append(
            {
                "resource_id": str(rid),
                "origin": origin,
                "agent_id": str(agent_id) if agent_id else None,
                "version": version,
                "name": name,
                "kind": kind,
                "is_default": preferred
                and not any(item["is_default"] for item in items),
                "context_limit": limit,
                "images": images,
                "permissions": summary.model_dump(mode="json"),
                "model_services": services,
                "external_tools": tools,
                "service_unknown": UNKNOWN in services,
            }
        )
        if kind == "external":
            from app.connectors.expert import preview as capability_preview

            items[-1]["capability"] = capability_preview(
                auth, user.scope, content.connection, getattr(selected, "read_only", False)
            )
        if selected is not None:
            items[-1]["has_tools"] = has_tools
            if delegated:
                items[-1]["delegated"] = delegated
        if (
            selected is None
            and kind == "native"
            and not (
                summary.writable_objects
                or summary.recipients
                or summary.external_targets
            )
        ):
            selection = Selection(resource_id=str(rid), version=version, mode="chat")
            items[-1]["fingerprint"] = fingerprint(
                selection, items[-1]["permissions"], images
            )
    return items


def resolve(auth, user, selection):
    items = targets(auth, user, selection)
    if not items:
        raise Rejected(409, "release_revoked", "目标或必要依赖已停用，请重新选择。")
    if items[0]["service_unknown"]:
        raise Rejected(409, "model_service_unknown", "无法确认模型接收方，请联系管理员重新发布或选择其他目标。")
    return items[0]


def preview(db, auth, user, body, *, source=None):
    selected = Selection.model_validate(
        body.model_dump(include=set(Selection.model_fields))
    )
    target = resolve(auth, user, selected)
    if (selected.mode == "supervisor") != (target["kind"] == "supervisor"):
        raise Rejected(409, "target_mismatch", "请按入口选择主管或专家。")
    sid = user.scope.scope_id
    if target["kind"] == "external" and (
        selected.instance or selected.mode not in ("once", "mention")
        or (selected.conversation_id and not target["capability"].get("continue_context"))
    ):
        raise Rejected(409, "unsupported_action", "此工具只支持单次调用，请新建任务。")
    if selected.conversation_id:
        existing = db.execute(
            """SELECT c.entry_mode,t.resource_id,t.version FROM conversation c
                    JOIN root_task r USING(scope_id,conversation_id)
                    JOIN task t USING(scope_id,root_id,revision_no)
                    WHERE c.scope_id=%s AND c.conversation_id=%s ORDER BY r.root_id,t.task_id LIMIT 1""",
            (sid, int(selected.conversation_id)),
        ).fetchone()
        if not existing:
            raise Rejected(404, "not_found", "找不到会话，请检查当前空间。")
        if selected.mode == "once" or existing != (
            selected.mode or "chat",
            int(selected.resource_id),
            selected.version,
        ):
            raise Rejected(
                409, "conversation_mismatch", "切换目标需要新建会话并重新上传附件。"
            )
    if selected.attachments:
        files.check(db, sid, selected, target["images"])
    permissions = target["permissions"]
    history = None
    instance = None
    fields = []
    capability = target.get("capability")
    if capability:
        fields = capability["fields"]
        if selected.attachments and "files" not in fields:
            raise Rejected(409, "unsupported_attachment", "此工具不接收文件，请移除附件。")
    elif permissions["external_targets"]:
        fields.extend(("instructions", "message"))
        if selected.conversation_id and target["model_services"]:
            from app import instances

            instance = instances.reusable(
                db, sid, int(selected.conversation_id), int(selected.resource_id), selected.version, selected.instance
            )
            if instance:
                rounds = db.execute(
                    """SELECT root_id::text,revision_no FROM visible_exchange
                       WHERE (scope_id,instance_id,resource_id,version)=(%s,%s,%s,%s) ORDER BY root_id""",
                    (sid, instance, int(selected.resource_id), selected.version),
                ).fetchall()
                if rounds:
                    history = {"instance_id": str(instance), "rounds": rounds}
                    fields.append("conversation_history")
        if selected.attachments:
            fields.append("attachments")
        if target.get("delegated"):
            fields.extend(("team_policy", "step_receipts"))
        if target["has_tools"]:
            fields.extend(("permitted_tool_definitions", "tool_results"))
        if any(service.startswith("MCP · ") for service in target["external_tools"]):
            fields.append("authorized_mcp_arguments")
    delegated = target.get("delegated")
    instance_id = str(instance) if instance else None
    approved = permissions
    if permissions["external_targets"] or capability or delegated:
        approved = dict(
            permissions, delegated=delegated, capability=capability,
            fields=fields, history=history, instance_id=instance_id,
        )
        if source and source["sources"]:
            approved["source"] = source
            fields.append("referenced_results")
            if any(item["files"] for item in source["sources"]):
                fields.append("referenced_files")
    return {
        **({"source": source} if source else {}),
        **({"delegated": delegated} if delegated else {}),
        "fingerprint": fingerprint(selected, approved, target["images"]),
        "read_only": selected.read_only,
        "permissions": permissions,
        "model_services": target["model_services"],
        "external_tools": target["external_tools"],
        "instance_id": instance_id,
        "history": history,
        "recipients": permissions["recipients"],
        "writable": permissions["writable_objects"],
        "external_fields": fields,
        **({"capability": capability} if capability else {}),
    }


def authorize(db, auth, user, body, *, source=None):
    if not (
        body.mode
        or body.fingerprint
        or body.attachments
        or body.instance
        or body.read_only
    ):
        if not auth.execute("SELECT to_regclass('chat_target') IS NOT NULL").fetchone()[
            0
        ]:
            return
        entry = auth.execute(
            "SELECT kind,content,builtins FROM chat_target WHERE scope_id=%s AND resource_id=%s AND version=%s",
            (user.scope.scope_id, int(body.resource_id), body.version),
        ).fetchone()
        if entry is None and not db.execute(
            "SELECT 1 FROM preset_release WHERE scope_id=%s AND resource_id=%s AND version=%s",
            (user.scope.scope_id, int(body.resource_id), body.version),
        ).fetchone():
            return
        if entry in (("native", None, None), ("native", None, [])):
            target = resolve(auth, user, body)
            if not any(target["permissions"][key] for key in ("external_targets", "recipients", "writable_objects")):
                return
    current = preview(db, auth, user, body, source=source)
    if body.fingerprint != current["fingerprint"]:
        raise Rejected(
            409, "permissions_changed", "目标或权限已变化，请重新确认本次允许的范围。"
        )
    if body.conversation_id and current["model_services"]:
        # A busy instance can finish after authorization. Never re-run auto-selection
        # and attach a history that wasn't in this approval.
        if current["instance_id"]:
            return InstanceSelection(mode="reuse", id=current["instance_id"])
        return InstanceSelection(mode="new")
