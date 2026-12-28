import pytest

from app.connectors.catalog.discovery import problems
from app.connectors.catalog.editor import member_view


def example(operation_type="string"):
    item = dict(tool="transfer", fields=["quantity"], query=None, read=None, stop=None)
    fields = dict(quantity={"type": "integer"}, internal={"type": "string"})
    if operation_type:
        fields["operation_id"] = {"type": operation_type}
    schema = dict(type="object", properties=fields, required=["quantity", "operation_id"])
    tool = dict(parameters=schema, result=None, fingerprint="f"*64, read_only=False)
    return dict(connection_id=4, scope_id=None, name="乙仓", version=1, disabled_at=None,
                draft=dict(capabilities=[item], endpoint="private", credential_id=5),
                report=dict(subject="service", protocol_version="2025-11-25", tools={"transfer": tool}))


@pytest.mark.parametrize("value", ["integer", None, "object"])
def test_submission_requires_a_string_operation_id(value):
    row = example(value)
    assert problems(row["draft"], row["report"])
    row = example()
    row["report"]["tools"]["transfer"]["parameters"]["required"] = ["quantity"]
    assert problems(row["draft"], row["report"])


def test_member_view_keeps_only_authorized_fields():
    row = example()
    assert not problems(row["draft"], row["report"])
    visible = member_view(row)
    assert "endpoint" not in visible and "credential_id" not in visible
    assert visible["references"][0]["origin"] == "shared"
    cap, = visible["capabilities"]
    assert cap["parameters"]["properties"] == {"quantity": {"type": "integer"}}
    assert cap["parameters"]["required"] == ["quantity"] and cap["actions"] == ["submit"]
