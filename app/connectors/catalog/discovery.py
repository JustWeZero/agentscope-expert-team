from hashlib import sha256
from typing import Literal

from jsonschema import Draft202012Validator
from pydantic import Field, SecretStr, field_validator

from app.identity import Rejected
from contracts.agents import Name
from contracts.tasks import Wire
from contracts.tools import Key
from contracts.tools.mcp import ToolSpec, payload


class Named(Wire):
    name: Name

    @field_validator("name")
    @classmethod
    def printable(cls, value):
        if not value.isprintable():
            raise ValueError("invalid name")
        return value


class Capability(Wire):
    tool: Key
    fields: list[Key] = Field(max_length=64)
    query: Key | None = None
    read: Key | None = None
    stop: Key | None = None


class Configuration(Named):
    protocol: Literal["mcp", "a2a"] = "mcp"
    binding: Literal["HTTP+JSON", "JSONRPC"] = "HTTP+JSON"
    card_url: str = Field(default="", max_length=1024)
    auth: Literal["none", "bearer"] = "bearer"
    stream: bool = False
    allow_files: bool = False
    allow_cancel: bool = False
    continue_context: bool = False
    endpoint: str = Field(max_length=1024)
    token: SecretStr | None = Field(default=None, repr=False)
    timeout: int = Field(default=10, ge=1, le=60)
    capabilities: list[Capability] = Field(default_factory=list, max_length=64)


class Trial(Wire):
    tool: Key
    arguments: dict


async def inspect_peer(peer) -> dict:
    """Return a bounded, reproducible MCP snapshot, without invoking any tool."""
    if not peer.subject:
        raise Rejected(409, "missing_subject", "无法核实服务身份，请联系服务维护者。")
    tools = {}
    for item in await peer.list_tools():
        try:
            spec = ToolSpec(name=item.name, description=item.description or "", parameters=item.input_schema)
            if item.output_schema is not None:
                ToolSpec(name=item.name, description="", parameters=item.output_schema)
            raw = payload(item.model_dump(by_alias=True, exclude_none=True), 65536)
            if b"\\u0000" in raw:
                raise ValueError("invalid tool")
        except (TypeError, ValueError):
            raise Rejected(422, "invalid_tool", "工具定义不受支持，请检查名称和输入输出结构。") from None
        hints = item.annotations
        tools[item.name] = {
            **spec.model_dump(), "result": item.output_schema,
            "read_only": bool(hints and hints.read_only_hint is True and hints.destructive_hint is not True),
            "fingerprint": sha256(raw).hexdigest(),
        }
    return dict(protocol_version=peer.protocol_version, subject=peer.subject,
                endpoint_fingerprint=peer.endpoint_fingerprint, tools=tools)


def changes(old, current):
    before = old["tools"] if old else {}
    after = current["tools"]
    fields = []
    for name in sorted(before.keys() & after.keys()):
        for group in ("parameters", "result"):
            left = (before[name][group] or {}).get("properties", {})
            right = (after[name][group] or {}).get("properties", {})
            if left != right:
                fields.append(dict(tool=name, group=group, added=sorted(right.keys() - left.keys()),
                                   removed=sorted(left.keys() - right.keys()),
                                   changed=sorted(k for k in left.keys() & right.keys() if left[k] != right[k])))
    return {
        "fields": fields,
        "added": sorted(after.keys() - before.keys()),
        "removed": sorted(before.keys() - after.keys()),
        "changed": {
            name: [field for field in ("parameters", "result", "read_only", "description")
                   if before[name][field] != after[name][field]] or ["fingerprint"]
            for name in sorted(before.keys() & after.keys())
            if before[name]["fingerprint"] != after[name]["fingerprint"]
        },
        "identity": bool(old and old["subject"] != current["subject"]),
        "endpoint": bool(old and old["endpoint_fingerprint"] != current["endpoint_fingerprint"]),
        "protocol": bool(old and old["protocol_version"] != current["protocol_version"]),
    }


def problems(draft, report):
    if draft.get("protocol") == "a2a":
        from app.connectors.a2a.catalog import issues

        return issues(draft, report)
    tools = report["tools"]
    selected = draft["capabilities"]
    names = {item["tool"] for item in selected}
    if not names or len(names) != len(selected):
        return ["请至少选择一个工具，且不要重复选择。"]
    errors = []
    for item in selected:
        name = item["tool"]
        if name not in tools:
            errors.append(f"{name} 不在实测清单内。")
            continue
        schema = tools[name]["parameters"]
        if not tools[name]["read_only"] and (
            "operation_id" not in schema.get("required", [])
            or schema.get("properties", {}).get("operation_id", {}).get("type") != "string"
        ):
            errors.append(f"{name} 可能写入，必须支持平台传入的字符串操作号。")
        fields = set(item["fields"])
        allowed = set(schema.get("properties", {})) - {"operation_id"}
        if (len(fields) != len(item["fields"]) or not fields <= allowed
                or not set(schema.get("required", [])) <= fields | {"operation_id"}):
            errors.append(f"{name} 的外发字段超出声明、重复或缺少必填项。")
        bound = [item[op] for op in ("query", "read", "stop") if item[op]]
        if not bound:
            continue
        if (len(set(bound)) != len(bound) or names.intersection(bound)
                or tools[name]["read_only"] or "operation_id" not in schema.get("required", [])):
            errors.append(f"{name} 的生命周期操作必须独立且能关联原操作号。")
        for op in ("query", "read", "stop"):
            key = item[op]
            if not key:
                continue
            target = tools.get(key)
            if (not target or target["read_only"] != (op != "stop")
                    or target["parameters"].get("required") != ["operation_id"]
                    or target["parameters"].get("properties", {}).get("operation_id", {}).get("type") != "string"):
                errors.append(f"{name} 的关联操作 {key} 不支持按原号执行此动作。")
    return errors


def trial_tool(report, draft, body):
    selected = next((item for item in draft["capabilities"] if item["tool"] == body.tool), None)
    tool = report["tools"].get(body.tool)
    if not selected or not tool or not tool["read_only"]:
        raise Rejected(403, "trial_denied", "这里只能试跑已检测且获准的只读工具。")
    try:
        payload(body.arguments)
    except ValueError:
        raise Rejected(422, "invalid_arguments", "请缩短试跑参数。") from None
    if (not body.arguments.keys() <= set(selected["fields"])
            or not Draft202012Validator(tool["parameters"]).is_valid(body.arguments)):
        raise Rejected(422, "invalid_arguments", "请按工具参数结构提供已授权的字段。")
    return tool


def trial_result(tool, reply):
    result = reply.structured_content
    schema = tool["result"]
    if reply.is_error or (schema is not None and not Draft202012Validator(schema).is_valid(result)):
        raise Rejected(502, "trial_failed", "服务拒绝了查询或返回格式与检测结果不符。")
    if result is None:
        result = [part.text for part in reply.content if part.type == "text"]
    try:
        if b"\\u0000" in payload(result, 65536):
            raise ValueError("invalid result")
    except ValueError:
        raise Rejected(502, "trial_failed", "结果过大或结构无效。") from None
    return result
