from jsonschema import Draft202012Validator

from app.connectors import catalog
from app.connectors.capabilities import CapabilityDenied, ResultUnknown, ToolFailed
from app.identity import Rejected
from contracts.tools.mcp import payload

from . import Session, network, session

LIMIT = 100 * 1024


def check_arguments(schema, arguments):
    try:
        payload(arguments)
        if Draft202012Validator(schema).is_valid(arguments):
            return
    except ValueError:
        pass
    raise CapabilityDenied("原作业的参数与已发布的只读工具不匹配。")


async def invoke(db, scope, binding, action, arguments, recheck, *, token=None):
    if action not in {"query", "read"}:
        raise CapabilityDenied("原作业的授权仅允许查询和读取。")
    tool = binding.tools.get(action)
    if tool is None:
        raise CapabilityDenied("此作业没有对应的已验证只读工具。")
    check_arguments(binding.report["tools"][tool]["parameters"], arguments)

    async def call(peer):
        try:
            report = await catalog.inspect_peer(peer)
        except Rejected as exc:
            if isinstance(exc, network.SecurityError):
                raise
            raise CapabilityDenied("无法核实原端点、账号或工具。") from None
        if report != binding.report:
            raise CapabilityDenied("无法核实原端点、账号或工具。")
        return await peer.call_tool(tool, arguments, authorize=recheck)

    if token is None:
        async with session(
            db,
            scope,
            binding.endpoint,
            binding.credential_id,
            binding.credential_version,
            shared=binding.shared,
            timeout=binding.timeout,
        ) as peer:
            reply = await call(peer)
    else:
        async with network.connect(network.target(binding.endpoint), token, timeout=binding.timeout) as peer:
            reply = await call(Session(peer, lambda: None))
    if reply.is_error:
        raise ToolFailed("原服务拒绝读取或查询此作业。")
    data = reply.structured_content
    schema = binding.report["tools"][tool]["result"]
    try:
        if (
            not isinstance(data, dict)
            or (schema is not None and not Draft202012Validator(schema).is_valid(data))
            or b"\\u0000" in payload(data, LIMIT)
        ):
            raise ValueError
    except ValueError:
        raise ResultUnknown("原服务未返回有效的作业数据。") from None
    return data
