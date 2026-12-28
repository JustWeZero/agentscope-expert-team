"""The same MCP publication and authorization checks for every external expert."""

import json
from collections.abc import Callable
from dataclasses import dataclass

from jsonschema import Draft202012Validator

from app.connectors import catalog, security
from app.identity import Rejected
from app.storage import Scope, scoped
from app.tools.capabilities import CapabilityDenied
from contracts.agents import ConnectionRef, PackageSource
from contracts.tasks import FileRef
from contracts.tools.mcp import payload


class MissingFields(ValueError):
    def __init__(self, fields: tuple[str, ...]):
        self.fields = fields
        super().__init__("请补充必填字段 " + "、".join(fields))


class ToolFailed(Exception):
    """The bound tool explicitly reported a failure."""


class ResultUnknown(Exception):
    """An authorized call may have reached the peer. It must not be replayed."""


def _check_keys(value, schema):
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        if value.keys() - properties.keys():
            raise CapabilityDenied("请只填写已声明的参数。")
        for key, field in value.items():
            _check_keys(field, properties[key])
    elif isinstance(value, list):
        for item in value:
            _check_keys(item, schema.get("items", {}))


@dataclass(frozen=True)
class Capability:
    ref: ConnectionRef
    endpoint: str
    credential_id: int
    credential_version: int
    timeout: int
    fields: tuple[str, ...]
    operations: dict[str, str]
    report: dict
    package_source: PackageSource | None = None

    @property
    def tool(self):
        return self.ref.tool

    @property
    def actions(self):
        return tuple(self.operations)

    @property
    def parameters(self):
        return self.report["tools"][self.tool]["parameters"]

    @property
    def result(self):
        return self.report["tools"][self.tool]["result"]

    @property
    def read_only(self):
        return self.report["tools"][self.tool]["read_only"]

    @property
    def subject(self):
        return self.report["subject"]

    @property
    def endpoint_fingerprint(self):
        return self.report["endpoint_fingerprint"]

    @property
    def protocol_version(self):
        return self.report["protocol_version"]

    def preview(self):
        card = self.report.get("card")
        result = dict(
            **({"protocol": "A2A", "binding": card["binding"],
                "continue_context": self.report.get("continue_context", False),
                "skill": self.report["tools"][self.tool]["skill"]} if card else {}),
            endpoint=self.endpoint, subject=self.subject, protocol_version=self.protocol_version,
            tool=self.tool, version=self.ref.version, fields=list(self.fields), actions=list(self.actions),
            read_only=self.read_only, parameters=self.parameters, result=self.result,
        )
        if self.package_source:
            result.update(label=self.package_source.expert_label, package_source=self.package_source.model_dump())
        return result

    def prepare(self, arguments: dict, *, action="submit", operation_id=None, files: tuple[FileRef, ...] = ()):
        if action not in self.operations:
            raise CapabilityDenied("此操作未经授权。")
        name = self.operations[action]
        tool = self.report["tools"][name]
        schema = tool["parameters"]
        allowed = set(self.fields) if action == "submit" else set()
        if not isinstance(arguments, dict) or "operation_id" in arguments or arguments.keys() - allowed:
            raise CapabilityDenied("请只发送本次允许的字段。")
        args = dict(arguments)
        if action != "submit" or not tool["read_only"] or "operation_id" in schema.get("required", ()):
            if not isinstance(operation_id, str) or not operation_id.strip() or "\0" in operation_id:
                raise CapabilityDenied("缺少有效的原操作号。")
            args["operation_id"] = operation_id
        try:
            args = json.loads(payload(args))
        except ValueError:
            raise CapabilityDenied("请检查参数格式和大小。") from None
        if files or "files" in args:
            if not files or payload(args.get("files")) != payload([item.model_dump() for item in files]):
                raise CapabilityDenied("请核对本次选中的文件版本。")
        _check_keys(args, schema)
        errors = Draft202012Validator(schema).iter_errors(args)
        if any(error.validator != "required" or error.path for error in errors):
            raise CapabilityDenied("请按工具声明的类型和范围填写参数。")
        missing = tuple(name for name in schema.get("required", ()) if name not in args)
        if missing:
            raise MissingFields(missing)
        return name, args

    def verify(self, report):
        if report != self.report:
            raise CapabilityDenied("服务身份、协议或工具已变化，请重新检测并发布。")

    def response(self, reply, *, action="submit", operation_id=None):
        if reply.is_error:
            raise ToolFailed("服务明确拒绝了本次操作。")
        result = reply.structured_content
        schema = self.report["tools"][self.operations[action]]["result"]
        if result is None and schema is None:
            parts = [part.text for part in reply.content if part.type == "text"]
            if parts:
                result = {"text": "\n".join(parts)}
        if not isinstance(result, dict) or (
            schema is not None and not Draft202012Validator(schema).is_valid(result)
        ):
            raise ResultUnknown("结果与服务声明不符，请核实原操作。")
        if (action != "submit" or not self.read_only or operation_id is not None) and (
            not operation_id or result.get("operation_id") != operation_id or result.get("state") == "unknown"
        ):
            raise ResultUnknown("服务未确认原操作，请按原号核实。")
        try:
            if b"\\u0000" in payload(result, 65536):
                raise ValueError
        except ValueError:
            raise ResultUnknown("服务结果过大或格式无效，请核实原操作。") from None
        return result


def resolve(db, scope: Scope, ref: ConnectionRef, *, for_shared=False, read_only=False) -> Capability:
    """Resolve in the caller's scoped transaction, including during a final authorization."""
    try:
        draft, report = catalog.resolve(db, scope, ref, for_shared=for_shared)
    except Rejected:
        raise CapabilityDenied("此连接或凭据版本不可用，请重新检查授权。") from None
    selected = next(item for item in draft["capabilities"] if item["tool"] == ref.tool)
    if read_only and not report["tools"][ref.tool]["read_only"]:
        raise CapabilityDenied("当前目标只允许只读工具。")
    operations = {"submit": ref.tool}
    operations.update({key: selected[key] for key in ("query", "read", "stop") if selected[key]})
    return Capability(
        ref, draft["endpoint"], draft["credential_id"], draft["credential_version"],
        draft["timeout"], tuple(selected["fields"]), operations, report,
    )


async def invoke(db, scope: Scope, ref: ConnectionRef, arguments: dict, *, authorize: Callable[[], None],
                 action="submit", read_only=False, operation_id=None, files: tuple[FileRef, ...] = ()):
    """No open transaction across I/O. The caller fences the task and records dispatch in authorize."""
    with scoped(db, scope):
        cap = resolve(db, scope, ref, read_only=read_only)
    name, args = cap.prepare(arguments, action=action, operation_id=operation_id, files=files)
    sent = False

    def admit():
        nonlocal sent
        with scoped(db, scope):
            if resolve(db, scope, ref, read_only=read_only) != cap:
                raise CapabilityDenied("连接授权已变更。")
        if authorize() is not None:
            raise CapabilityDenied("无法确认本次授权。")
        sent = True

    try:
        async with security.session(
            db, scope, cap.endpoint, cap.credential_id, cap.credential_version,
            shared=ref.origin == "shared", timeout=cap.timeout,
        ) as peer:
            try:
                cap.verify(await catalog.inspect_peer(peer))
            except Rejected:
                raise CapabilityDenied("无法确认当前服务和工具定义。") from None
            reply = await peer.call_tool(name, args, authorize=admit)
    except security.SecurityError:
        if sent:
            raise ResultUnknown("未收到有效回执，请核实原操作。") from None
        raise CapabilityDenied("无法核实服务身份或连接凭据。") from None
    return cap.response(reply, action=action, operation_id=args.get("operation_id"))
