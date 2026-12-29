import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app import tools
from app.jobs import native
from app.runner import subcalls


def test_temporary_child_is_denied_before_reserving_or_sending():
    checkpoint = Mock(store=None)
    with pytest.raises(tools.Denied):
        asyncio.run(subcalls.start(None, checkpoint, "turn", "call", {}))
    checkpoint.begin.assert_not_called()


def test_missing_child_permission_denied_before_reservation():
    turn = SimpleNamespace(authorized=lambda: nullcontext(None), tools={})
    checkpoint = Mock()
    with pytest.raises(tools.Denied):
        asyncio.run(subcalls.start(turn, checkpoint, "turn", "call", {}))
    checkpoint.begin.assert_not_called()


def test_parent_and_sibling_cannot_read_private_child_job(monkeypatch):
    job = uuid4()

    def execute(_, params):
        return SimpleNamespace(
            fetchone=lambda: ("succeeded", None) if params[-2:] == ("child_a", job) else None
        )

    turn = SimpleNamespace(
        key=(1, 2, 3), msg=SimpleNamespace(revision_no=1), db=SimpleNamespace(execute=execute)
    )
    monkeypatch.setattr(native, "_authorize", lambda *args: None)
    assert native.available(turn, None, job, call_path="child_a")
    for path in ("root", "child_b"):
        with pytest.raises(tools.Denied):
            native.available(turn, None, job, call_path=path)
