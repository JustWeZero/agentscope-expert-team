import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/e2e/p2"))

from authority import RUN, create, members, request, response, submit
from scopes import once

from app.waits.resume import scan


def test_versioned_question():
    with members() as state:
        create(state)
        root, _ = submit(state, state.selection)

        def run(outcome, calls=(), *, recovered=False):
            state.model.book.clear()
            with response(state, calls):
                return RUN(
                    state.db,
                    state.admin,
                    state.gateway,
                    state.store,
                    root,
                    outcome=outcome,
                    recovered=recovered,
                )

        old = run("waiting", [("ask_user", {"question": "哪一个批次？"})])
        assert len(state.model.book) == 1
        (question,) = request(state.user, "questions")["questions"]
        assert question["wait_version"] == 1
        assert state.admin.execute(
            """SELECT t.holder,t.due,w.resumed_epoch,w.checkpoint_step,w.input_watermark
               FROM task t JOIN execution_wait w USING (scope_id,task_id,attempt_no)
               WHERE t.root_id=%s""",
            (int(root),),
        ).fetchone() == (None, None, None, 1, int(old.offer.message.event_id))
        assert scan(state.db) == 0

        def budget():
            return state.admin.execute(
                """SELECT used,started_at,stopped_at FROM execution_budget
                   WHERE task_id=%s""",
                (int(root),),
            ).fetchone()

        parked = budget()
        assert parked[2] is not None

        body = {
            key: question[key]
            for key in (
                "root_id",
                "task_id",
                "attempt_no",
                "revision_no",
                "question_id",
                "wait_version",
            )
        }
        body.update(command="reply", answer="批次 123")
        path = f"tasks/{root}/replies"
        request(state.user, path, body | {"wait_version": 2}, status=409, **once())
        request(
            state.user,
            path,
            body | {"root_id": str(int(root) + 1)},
            status=409,
            **once(),
        )
        key = once()
        first = request(state.user, path, body, **key)
        assert request(state.user, path, body, **key) == first
        request(state.user, path, body, status=409, **once())
        assert request(state.user, "questions")["questions"] == []
        assert budget() == parked, "Queued replies must not restart the execution clock"
        state.admin.execute(
            """UPDATE execution_budget SET started_at=started_at-interval '16 minutes',
                      stopped_at=stopped_at-interval '16 minutes'
               WHERE task_id=%s""",
            (int(root),),
        )

        new = run("done", recovered=True)
        assert new.holder != old.holder
        assert budget()[1] > parked[1]
        assert len(state.model.book) == 1
        messages = state.model.book[0]["messages"]
        assert [message["role"] for message in messages].count("user") == 1
        assert any(message["role"] == "tool" and "123" in message["content"] for message in messages)
        assert scan(state.db) == 0
        assert state.admin.execute(
            "SELECT wait_version,resumed_epoch FROM execution_wait WHERE root_id=%s",
            (int(root),),
        ).fetchall() == [(1, 2)]
