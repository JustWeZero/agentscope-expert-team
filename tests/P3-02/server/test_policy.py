"""PI-04 checks happen before the scoped record SELECT."""

import json

import pytest

from app.gateway.policy import Policy
from app.tools import Binding, Denied, validate
from contracts.tools import ReadTool


def test_object_and_query_shape():
    binding = Binding(
        9,
        2,
        ReadTool(
            name="lookup",
            description="读取本人获授权的对象",
            object_id="approved",
            fields=("title",),
        ),
    )

    def call(**extra):
        args = {"object_id": "approved", "field": "title"} | extra
        return {"function": {"name": "lookup", "arguments": json.dumps(args)}}

    assert validate(binding, call()).object_id == "approved"
    assert validate(binding, call(field="undeclared")) is None
    for input_args in (
        {"object_id": "foreign"},
        {"workspace_id": "2"},
        {"scope_id": "3"},
    ):
        with pytest.raises(Denied):
            validate(binding, call(**input_args))


def test_empty_ceiling_and_default_denial_of_unknown_native_effects():
    assert not Policy(read_only=True).permits("new_action", native=True)
    assert not Policy(allowed_tools=frozenset()).permits("calculate", native=True)
    assert Policy(read_only=True).permits("file_read", native=True)
