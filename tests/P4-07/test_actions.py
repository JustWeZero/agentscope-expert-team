import pytest
from mcp import types

from app.connectors.capabilities import Capability, CapabilityDenied, ResultUnknown
from contracts.agents import ConnectionRef


@pytest.mark.parametrize("action, tool", [("query", "status"), ("read", "fetch"), ("stop", "halt")])
def test_exact_action_and_receipt(action, tool):
    ref = ConnectionRef(origin="personal", id="1", version=1, tool="agent", fingerprint="a" * 64)
    schema = dict(type="object", properties={"operation_id": {"type": "string"}}, required=["operation_id"])
    report = {"tools": {
        "agent": dict(read_only=False),
        tool: dict(read_only=action != "stop", parameters=schema, result=schema),
    }}
    cap = Capability(ref, "https://internal.invalid/mcp", 2, 1, 10, (), {action: tool}, report)
    assert cap.prepare({}, action=action, operation_id="1") == (tool, {"operation_id": "1"})
    for other in {"submit", "query", "read", "stop", "follow_up"} - {action}:
        with pytest.raises(CapabilityDenied):
            cap.prepare({}, action=other, operation_id="1")
    with pytest.raises(CapabilityDenied):
        cap.prepare({"operation_id": "2"}, action=action, operation_id="1")
    reply = types.CallToolResult(content=[], structuredContent={"operation_id": "1"})
    assert cap.response(reply, action=action, operation_id="1") == {"operation_id": "1"}
    with pytest.raises(ResultUnknown):
        cap.response(reply, action=action, operation_id="2")
