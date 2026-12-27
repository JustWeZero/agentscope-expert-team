from uuid import uuid4

import pytest
from test_recovery import ADMIN, TOOL, leases, prepare, takeover

from app.catalog.presets import publish
from app.identity import Rejected
from app.models.broker import Broker, Connection
from app.runner.tools import invoke, seal
from app.storage import scoped
from app.tasks.queries import events, prior_turns, snapshot


def test_takeover_preserves_committed_activity_only():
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
            tools=[(tool, {"code": "321"})],
        )
        turn, cp, _, state, rid, budget = prepare(db, expert, broker, duration=4)
        root = int(turn.msg.root_id)
        binding = turn.tools["get"]

        def publish_request(scope):
            seal(turn, scope, state, 1, rid, None, binding)
            turn._record("expert.intermediate", "查询中", step=1, call_id="call-a")

        assert cp.save(1, {}, state, request_id=rid, on_publish=publish_request)
        assert invoke(turn, cp, budget, 2, binding, state)
        with turn.authorized():
            turn._record("expert.delta", "old fragment")
            turn._record("expert.reasoning", "old reasoning")
        with scoped(reader, ADMIN):
            before = snapshot(reader, 1, root)
            assert (
                before.progress == "old fragment"
                and before.reasoning == "old reasoning"
            )
            assert [item.kind for item in before.activity] == [
                "step.completed",
                "expert.intermediate",
                "tool.started",
                "tool.finished",
            ]
            assert before.activity[-1].tool.value == "321"

        new, _ = takeover(db, turn, cp)
        with scoped(reader, ADMIN):
            view = snapshot(reader, 1, root)
            assert view.activity == before.activity
            assert view.progress is None and view.reasoning is None
            page = events(reader, 1, root, 0, 100)
            assert "old fragment" not in page.model_dump_json()
            assert "old reasoning" not in page.model_dump_json()
            finished = [e for e in page.events if e.kind == "tool.finished"]
            assert len(finished) == 1 and finished[0].tool.value == "321"
        with scoped(reader, leases["MEMBER"]), pytest.raises(Rejected) as exc:
            snapshot(reader, 2, root)
        assert exc.value.status == 404
        with new.authorized() as scope:
            new.publish(scope, reason="model_unknown")
        with scoped(reader, ADMIN):
            history = prior_turns(
                reader,
                1,
                int(view.conversation_id),
                root + 1,
                expert.resource_id,
                expert.version,
                include_reasoning=True,
            )
            assert history[0].activity == before.activity
        db.execute("UPDATE preset_tool SET revoked_at=clock_timestamp()")
        with scoped(reader, ADMIN):
            assert all(not item.tool for item in snapshot(reader, 1, root).activity)
            assert all(not item.tool for item in events(reader, 1, root, 0, 100).events)
