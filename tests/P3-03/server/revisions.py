"""One root waits while a second runs. No old input can reactivate a retired branch."""

import json
import runpy

from boundaries import (
    BASE,
    TESTS,
    action,
    expect,
    fixture,
    installed,
    key,
    seed,
    snapshot,
    submit,
)

waiting = runpy.run_path(str(TESTS / "P1-23/server/fixtures.py"))["seed"]


def main():
    with fixture() as (_, db, user, _):
        agent = installed(db)
        first = expect(submit(user, agent))
        root = first["root_id"]
        path = f"{BASE}/tasks/{root}"
        active = snapshot(user, root)
        for cmd, url in [("guide", "guides"), ("follow_up", "follow-ups")]:
            body = action(active, cmd) | {
                "message": "金额用万元展示" if cmd == "guide" else "做完再比较去年"
            }
            headers = key()

            inputs = [
                expect(user.post(path + "/" + url, json=body, headers=headers))
                for _ in range(2)
            ]
            assert inputs[0] == inputs[1]
        nodes = seed(db, root, (agent.resource_id, agent.version))
        db.execute(
            "UPDATE task SET state='running',holder='test',lease_epoch=1 WHERE task_id=%s",
            (nodes["leaf"],),
        )
        waiting(db, root)
        pending = snapshot(user, root)
        question = pending["questions"][0]
        other = expect(submit(user, agent, conversation=first["conversation_id"]))[
            "root_id"
        ]
        assert other != root and snapshot(user, other)["state"] == "active"
        revision = action(pending, "revise") | {"message": "只报告本季"}
        headers = key()
        change = user.post(path + "/revise", json=revision, headers=headers)
        assert expect(change) == expect(
            user.post(path + "/revise", json=revision, headers=headers)
        )
        now = snapshot(user, root)
        assert now["revision_no"] == 2 and now["questions"] == []
        assert [i["state"] for i in now["inputs"]] == ["discarded", "discarded"]
        reply = {
            k: v
            for k, v in question.items()
            if k not in ("text", "recipient_id", "conversation_id")
        }
        expect(
            user.post(
                path + "/replies",
                json=reply | {"command": "reply", "answer": "旧答案"},
                headers=key(),
            ),
            409,
            "stale_action",
        )
        expect(
            user.post(path + "/revise", json=revision, headers=key()),
            409,
            "stale_action",
        )
        states = db.execute(
            "SELECT state FROM task WHERE root_id=%s AND revision_no=1", (root,)
        ).fetchall()
        assert states == [("cancelled",)] * 4, states
        import psycopg

        try:
            db.execute(
                "UPDATE task SET state='done' WHERE task_id=%s", (nodes["leaf"],)
            )
        except psycopg.errors.CheckViolation:
            pass
        else:
            raise AssertionError("late result committed")
        counts = db.execute("""SELECT t.root_id,t.revision_no,count(*) FROM outbox o JOIN task t USING(scope_id,task_id)
          WHERE action='dispatch' AND consumed_at IS NULL GROUP BY 1,2 ORDER BY 1""").fetchall()
        assert counts == [(int(root), 2, 1), (int(other), 1, 1)], counts
        expect(user.post(path + "/cancel", json=action(now, "cancel"), headers=key()))
        assert snapshot(user, other)["state"] == "active"
        print(
            json.dumps(
                {
                    "status": "PASS",
                    "old_cancelled": 4,
                    "stale_question": 409,
                    "discarded_inputs": 2,
                    "late_result": "blocked",
                    "unrelated_redispatch": 0,
                }
            )
        )


if __name__ == "__main__":
    main()
