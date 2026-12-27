"""Hide an interrupted tool start after a different worker takes over."""

from unittest.mock import patch
from uuid import uuid4

import pytest
from test_recovery import ADMIN, TOOL, leases, prepare, takeover

from app.catalog.presets import publish
from app.models.broker import Broker, Connection
from app.runner.tools import invoke, seal
from app.storage import scoped
from app.tasks.queries import events, snapshot


def test_old_unfinished_tool_does_not_reappear():
    with leases["lab"]() as (db, reader, _):
        route = Connection(ADMIN, uuid4(), "fixture", "fixed", "deterministic")
        broker = Broker("deterministic", [(route, None)])
        tool = TOOL.model_copy(update={"display_fields": ("code",)})
        expert = publish(
            db,
            ADMIN,
            broker,
            route,
            context_limit=2048,
            tools=[(tool, {"code": "fixture value"})],
        )
        old, checkpoint, _, state, request_id, budget = prepare(db, expert, broker, duration=5)
        root = int(old.msg.root_id)
        scope_id = ADMIN.scope_id
        binding = old.tools["get"]

        def publish_request(scope):
            seal(old, scope, state, 1, request_id, None, binding)
            old._record("expert.intermediate", "准备查询记录", step=1, call_id="call-a")

        assert checkpoint.save(1, {}, state, request_id=request_id, on_publish=publish_request)
        with (
            patch("app.tools.lookup", side_effect=RuntimeError("interrupted read")),
            pytest.raises(RuntimeError, match="interrupted read"),
        ):
            invoke(old, checkpoint, budget, 2, binding, state)
        with scoped(reader, ADMIN):
            before = snapshot(reader, scope_id, root)
            assert [item.kind for item in before.activity] == [
                "step.completed",
                "expert.intermediate",
                "tool.started",
            ]

        active, _ = takeover(db, old, checkpoint)
        with scoped(reader, ADMIN):
            after = snapshot(reader, scope_id, root)
            assert after.activity == before.activity[:2]
            page = events(reader, scope_id, root, 0, 100)
            (start,) = [item for item in page.events if item.kind == "tool.started"]
            assert start.event_id == before.activity[-1].event_id
            assert start.step_no is None and start.tool is None and start.delta is None
            assert all(item.kind != "tool.finished" for item in page.events)

        with active.authorized() as scope:
            active.publish(scope, reason="tool_unknown")
        with scoped(reader, ADMIN):
            failed = snapshot(reader, scope_id, root)
            assert failed.activity == after.activity
            assert failed.blocked and failed.blocked.code == "tool_unknown"
