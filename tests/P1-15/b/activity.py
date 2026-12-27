"""Read-side projection tests with synthetic events in an isolated PostgreSQL."""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-11")]
from lab import ADMIN, MEMBER, lab, start
from peer import MODEL, provider

from app.catalog.presets import publish
from app.identity import Rejected
from app.models.broker import Broker, Connection
from app.storage import scoped
from app.tasks.commands import cancel
from app.tasks.queries import events, snapshot


def check(fixture, expert, target):
    admin, tasks, _ = fixture
    _, ticket = start(*fixture, ADMIN, expert)
    message = ticket.offer.message
    root, task = int(message.root_id), int(message.task_id)

    def record(kind, step, *, body=None, failure=None, steps=None, ms=None):
        event = admin.execute(
            """INSERT INTO event(scope_id,task_id,attempt_no,lease_epoch,kind,
               step_no,remaining_steps,remaining_ms)
               VALUES(1,%s,1,%s,%s,%s,%s,%s) RETURNING event_id""",
            (task, int(ticket.offer.lease_epoch), kind, step, steps, ms),
        ).fetchone()[0]
        if body or failure:
            admin.execute(
                """INSERT INTO expert_output(scope_id,task_id,attempt_no,event_id,body,failure)
                   VALUES(1,%s,1,%s,%s,%s)""",
                (task, event, body, failure),
            )

    record("expert.intermediate", 1, body="Note")
    # Even if a writer erroneously attaches a receipt to a tool event, the
    # API must expose only its progress marker.
    record("tool.started", 2, body="NEVER-PUBLIC")
    with scoped(tasks, ADMIN):
        view = snapshot(tasks, 1, root)
        page = events(tasks, 1, root, 0, 50)
        assert [r.kind for r in view.activity] == [
            "expert.intermediate",
            "tool.started",
        ]
        assert view.activity[0].delta == "Note" and view.activity[1].step_no == 2
        assert view.progress is None and view.answer is None and view.budget is None
        assert page.events[-2].delta == "Note" and page.events[-1].step_no == 2
        assert "NEVER-PUBLIC" not in view.model_dump_json() + page.model_dump_json()
    with scoped(tasks, MEMBER):
        try:
            snapshot(tasks, 2, root)
        except Rejected as error:
            assert error.status == 404
        else:
            raise AssertionError("unexpected cross-member access")

    with admin.transaction():
        if target == "failed":
            record("tool.finished", 2)
            record("task.failed", 3, failure="budget_exhausted", steps=0, ms=5000)
        else:
            record("task.waiting", 2)
        admin.execute(
            """UPDATE task SET state=%s,holder=NULL,claimed_at=NULL,due=NULL
               WHERE task_id=%s""",
            (target, task),
        )
        admin.execute("UPDATE root_task SET state=%s WHERE root_id=%s", (target, root))
    with scoped(tasks, ADMIN):
        view = snapshot(tasks, 1, root)
        assert view.state == target and view.answer is None
        if target == "failed":
            assert view.blocked.code == "budget_exhausted"
            assert view.budget.model_dump() == {
                "step_no": 3,
                "remaining_steps": 0,
                "remaining_ms": 5000,
            }
        else:
            assert not view.blocked and len(view.activity) == 2
            cancel(tasks, 1, root, view.allowed_actions[0], uuid4().hex)
            stopped = snapshot(tasks, 1, root)
            assert stopped.state == "cancelled" and not stopped.activity


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("requires Python assertions")
    with lab() as fixture, provider("fixture") as peer:
        route = Connection(
            ADMIN, uuid4(), peer.name, MODEL, "controlled", peer.endpoint, uuid4()
        )
        broker = Broker("controlled", [(route, SecretStr(peer.secret))])
        expert = publish(fixture[0], ADMIN, broker, route, context_limit=2048)
        check(fixture, expert, "waiting")
        check(fixture, expert, "failed")
    print(
        json.dumps(
            {
                "utc": datetime.now(UTC).isoformat(),
                "case": "activity_projection",
                "synthetic_events": True,
                "member_status": 404,
                "private_body_visible": False,
                "waiting_cancelled": True,
                "budget_checked": True,
            }
        )
    )
