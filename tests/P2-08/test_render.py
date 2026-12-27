import json
import pytest

from app.results.render import inspect

BASE = {
    "kind": "bar",
    "version": 1,
    "columns": ["地区", "金额"],
    "rows": [["甲", 42], ["乙", -1]],
}


@pytest.mark.parametrize(
    "payload",
    [
        {"version": True},
        {"version": 2},
        {"kind": "pie"},
        {"columns": ["地区"]},
        {"columns": ["", "金额"]},
        {"columns": ["金额", "金额"]},
        {"rows": [["甲", True]]},
        {"rows": [["甲", "3"]]},
        {"rows": [["甲", 1e30]]},
        {"rows": [["甲", float("nan")]]},
        {"rows": [["甲", {}]]},
        {"rows": []},
        {"rows": [["A", 1]] * 501},
        {"kind": "table", "rows": [["甲", []]]},
    ],
)
def test_fallback(payload):
    assert inspect(json.dumps(BASE | payload)) == ("text", "unknown")


def test_data_cannot_attest_itself():
    assert inspect(json.dumps(BASE | {"verified": True})) == ("bar", "unknown")
    assert inspect(json.dumps(BASE | {"kind": "table"})) == ("table", "unknown")
    assert inspect("<script>alert(1)</script>") == ("text", "unknown")
    assert inspect(json.dumps(BASE | {"isError": True})) == ("text", "error")
    assert inspect(json.dumps(BASE), "denied") == ("text", "error")
