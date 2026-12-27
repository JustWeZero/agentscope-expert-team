from itertools import product

import pytest

from app.access import Personal, Preset, Shared, allowed
from app.identity import Identity, Workspace
from app.storage import Scope


@pytest.mark.parametrize(
    "role,manager", list(product(("member", "admin", "owner"), (True, False)))
)
def test_management_does_not_grant_private_access(role, manager):
    user = Identity(
        Scope(7, 1, 2, 3),
        "user@example.test",
        role,
        {2: Workspace("public", None, manager), 4: Workspace("personal", None, False)},
    )
    for action in ("read", "edit", "delete"):
        for kind in (
            "prompt",
            "connection",
            "tool",
            "variable",
            "preference",
            "model",
            "credential",
        ):
            assert not allowed(user, action, Personal(1, 8, kind))
            assert not allowed(user, action, Personal(9, 3, kind))
            assert allowed(user, action, Personal(1, 3, kind)) == (kind != "model")
        assert not allowed(user, action, Shared(1, 4, True))
        assert not allowed(user, action, Shared(9, 2, True))
        assert not allowed(user, action, Preset(9, True))
        assert allowed(user, action, Shared(1, 2, True)) == (
            action == "read" or manager
        )
        assert allowed(user, action, Shared(1, 2, False)) == manager
        assert allowed(user, action, Preset(1, True)) == (
            action == "read" or role != "member"
        )
        assert allowed(user, action, Preset(1, False)) == (role != "member")


def test_personal_model_requires_own_personal_workspace():
    user = Identity(
        Scope(8, 1, 4, 3),
        "user@example.test",
        "member",
        {4: Workspace("personal", None, False)},
    )
    assert allowed(user, "edit", Personal(1, 3, "model"))
    assert not allowed(user, "edit", Personal(1, 5, "model"))
    assert not allowed(user, "edit", Shared(1, 4, True))
