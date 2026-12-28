"""Adapt a confirmed card to the versioned external expert catalog."""

import re
from hashlib import sha256
from typing import Literal

from pydantic import Field

from app.catalog import agents
from app.catalog.agents.options import list_options
from app.catalog.releases import versions
from app.catalog.shared import editor as workspace
from app.connectors import security
from app.connectors.catalog import references
from app.connectors.catalog.discovery import Named
from app.identity import Rejected
from contracts.agents import CreateAgent
from contracts.tasks import Wire


class CardRequest(Wire):
    card_url: str = Field(min_length=1, max_length=1024)
    binding: Literal["HTTP+JSON", "JSONRPC"]


async def discover(body):
    from . import outbound

    try:
        return await outbound.discover(body.card_url, binding=body.binding)
    except outbound.WireError:
        raise Rejected(422, "invalid_card", "无法验证公开的 Agent Card，请检查网络策略、版本、绑定和模态。") from None


def token(db, scope, draft, shared):
    if draft["auth"] == "none":
        return None
    site = security.target(draft["endpoint"])
    _, secret = security._read(db, scope, site, draft["credential_id"], draft["credential_version"], shared)
    return secret.get_secret_value()


def local_key(skill):
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", skill):
        return skill
    return "skill_" + sha256(skill.encode()).hexdigest()[:32]


def snapshot(draft, card):
    if (card["endpoint"] != draft["endpoint"] or card["auth"] != draft["auth"]
            or card["binding"] != draft["binding"] or card["protocol_version"] != "1.0"):
        raise Rejected(409, "mcp_changed", "服务地址、鉴权或协议已变化，请重新读取并确认卡片。")
    tools = {}
    allowed = {item["tool"]: item["fields"] for item in draft["capabilities"]}
    for skill, item in card["skills"].items():
        name = local_key(skill)
        if name in tools:
            raise Rejected(422, "invalid_card", "技能标识冲突。")
        fields = allowed.get(name, [])
        tools[name] = dict(
            name=name, skill=skill, description=item["description"], read_only=False,
            fingerprint=sha256((card["fingerprint"] + "/" + skill).encode()).hexdigest(),
            parameters={"type": "object", "properties": {f: {} for f in fields},
                        "additionalProperties": False}, result=None,
        )
    return dict(card=card, continue_context=draft["continue_context"], subject=card["name"], protocol_version=card["protocol_version"],
                endpoint_fingerprint=card["endpoint_fingerprint"], tools=tools)


def issues(draft, report):
    if draft["stream"] and not report["card"]["streaming"]:
        return ["该服务不支持流式响应，请关闭流式选项。"]
    items = draft["capabilities"]
    if not items or len({i["tool"] for i in items}) != len(items):
        return ["请选择不重复的 A2A 技能。"]
    for item in items:
        tool = report["tools"].get(item["tool"])
        fields = item["fields"]
        if not tool or not fields or len(set(fields)) != len(fields) or "operation_id" in fields:
            return ["请核对技能和外发字段，操作号由平台管理。"]
        skill = report["card"]["skills"][tool["skill"]]
        if "text/plain" not in skill["input_modes"] or "text/plain" not in skill["output_modes"]:
            return ["仅支持可收发纯文本的技能。"]
        if "files" in fields and (draft["binding"] == "JSONRPC" or not draft["allow_files"]):
            return ["外发文件需要 HTTP+JSON 和显式授权。"]
    return []


def publish_workers(db, user, row):
    shared = row["scope_id"] is None
    for ref in references(row):
        label = f' · {ref.tool} #{ref.id} v{ref.version}'
        name = (row["name"][:max(1, 80-len(label))] + label)[:80]
        body = CreateAgent(kind="external", name=name, connection=ref)
        if shared:
            aid = int(workspace.create(db, user, body)["id"])
            workspace.publish(db, user, aid, agents.draft_etag(str(aid), 1), Named(name=name))
        else:
            key = f"a2a/{ref.id}/{ref.version}/{ref.tool}"
            aid = int(agents.create(db, user, body, key, list_options))
            versions.publish(db, user, aid, agents.draft_etag(str(aid), 1), versions.Publish(name=name))
