import pytest

from app.connectors.catalog.discovery import Trial, problems, trial_tool
from app.identity import Rejected


def tool(read_only, **fields):
    return {"read_only": read_only,
            "parameters": {"type": "object", "required": list(fields),
                           "properties": {name: {"type": kind} for name, kind in fields.items()}}}


REPORT = {"tools": {
    "submit": tool(False, operation_id="string", quantity="integer"),
    "lookup": tool(True, operation_id="string"),
    "stop": tool(False, operation_id="string"),
    "agent": tool(True, date="string"),
}}


def config(**changes):
    main = dict(tool="submit", fields=["quantity"], query="lookup", read=None, stop="stop")
    return {"capabilities": [main | changes]}


@pytest.mark.parametrize("invalid", [
    {"tool": "missing"}, {"fields": ["operation_id", "quantity"]}, {"fields": []},
    {"fields": ["quantity", "quantity"]}, {"query": "agent"}, {"query": "stop"},
    {"stop": "lookup"}, {"read": "lookup"}, {"query": "missing"}, {"stop": "submit"},
])
def test_lifecycle_must_match_detected_schema(invalid):
    assert not problems(config(), REPORT)
    assert problems(config(**invalid), REPORT)


def test_only_selected_read_only_fields_reach_trial():
    draft = config(tool="agent", fields=["date"], query=None, stop=None)
    valid = Trial(tool="agent", arguments={"date": "2026-12-01"})
    assert trial_tool(REPORT, draft, valid)["read_only"]
    with pytest.raises(Rejected) as err:
        trial_tool(REPORT, draft, Trial(tool="agent", arguments={"date": "", "other": "secret"}))
    assert err.value.status == 422
    with pytest.raises(Rejected) as err:
        trial_tool(REPORT, config(), valid)
    assert err.value.status == 403
