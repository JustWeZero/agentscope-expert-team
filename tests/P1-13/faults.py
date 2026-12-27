"""Force loss of authority, interrupted publication, expiry and a broken pool."""

from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import httpx
from lab13 import emit, lab

from app.gateway import Turn
from app.runner import run_once
from app.worker import Worker


def run():
    lease = 8
    with (
        lab("controlled", lease=lease) as (
            admin,
            db,
            pool,
            gateway,
            store,
            expert,
            server,
            base,
            accounts,
            _,
        ),
        httpx.Client(
            base_url=base, headers={"X-Requested-With": "aet-web"}, trust_env=False
        ) as api,
    ):
        assert api.post("auth/login", json=accounts["owner"]).status_code == 200

        def command(path, body):
            return api.post(path, headers={"Idempotency-Key": uuid4().hex}, json=body)

        def send():
            return command(
                "tasks",
                {
                    "command": "submit",
                    "resource_id": str(expert.resource_id),
                    "version": expert.version,
                    "message": "只回复地名。",
                },
            )

        with Worker(
            pool.args[-1],
            pool.key,
            isolation="sandbox",
            pool_id=uuid4(),
            slot_id=uuid4(),
        ) as basic:
            denied = send()
            assert (
                denied.status_code == 503
                and denied.json()["error"]["code"] == "executor_unavailable"
            )
            emit("basic_only", status=denied.status_code, posts=len(server.book))
            assert basic.retire()

        with pool:
            original = pool.call

            def trial(case, expected):
                calls = len(server.book)
                path = "tasks/" + send().raise_for_status().json()["root_id"]
                renewals = []

                def intercept(op, **body):
                    # The reasoning heartbeat now renews even on a silent stream.
                    # Drop renewals after the POST so this trial actually loses its lease.
                    if case == "expired" and op == "renew" and len(server.book) > calls:
                        return None
                    result = original(op, **body)
                    if op == "renew":
                        renewals.append(monotonic() - start)
                    if op == "complete":
                        if case == "wrong_context":
                            result["agent_state"]["context"][0]["content"][0][
                                "text"
                            ] = "错误输入"
                        elif case == "late_cancel":
                            snap = api.get(path).raise_for_status().json()
                            command(
                                path + "/cancel", snap["allowed_actions"][0]
                            ).raise_for_status()
                    if case == "pipe_loss" and op == "infer":
                        pool.proc.kill()
                        pool.proc.wait(timeout=5)
                    return result

                start = monotonic()
                with patch.object(pool, "call", intercept):
                    while not (result := run_once(pool, db, gateway, store)):
                        assert monotonic() - start < 6
                        sleep(0.05)
                if case == "expired":
                    assert result["outcome"] == "lost", result
                    old = api.get(path).raise_for_status().json()
                    assert not old["progress"] and not old["answer"]
                    emit("expired_lease", result=result, partial_visible=False)
                    start = monotonic()
                    while not (result := run_once(pool, db, gateway, store)):
                        assert monotonic() - start < 6
                        sleep(0.05)
                    assert int(result["epoch"]) == 2
                snap = api.get(path).raise_for_status().json()
                task = int(snap["task"]["task_id"])
                row = admin.execute(
                    """SELECT
                      (SELECT count(*) FROM current_checkpoint WHERE task_id=%s),
                      (SELECT count(*) FROM event WHERE task_id=%s AND kind='task.done'),
                      (SELECT count(*) FROM event WHERE task_id=%s AND kind='step.completed'),
                      (SELECT outcome FROM model_call WHERE task_id=%s)""",
                    (task,) * 4,
                ).fetchone()
                emit(
                    case,
                    result=result,
                    rows=row,
                    posts=len(server.book) - calls,
                    renewals_s=renewals,
                    state=snap["state"],
                    blocked=snap["blocked"],
                )
                assert result["outcome"] == expected
                assert len(server.book) - calls == (case != "pipe_loss")
                if expected == "done":
                    assert snap["answer"] == "".join(server.parts) and row[:2] == (1, 1)
                    assert len(renewals) >= 3 and renewals[-1] - renewals[0] > lease
                else:
                    assert (
                        not snap["answer"]
                        and not snap["progress"]
                        and row[:3] == (0, 0, 0)
                    )
                    if case == "late_cancel":
                        assert snap["state"] == "cancelled"
                    else:
                        assert (
                            snap["state"] == "failed"
                            and snap["blocked"]["code"] == expected
                        )

            trial("wrong_context", "invalid_candidate")
            trial("late_cancel", "lost")
            publish = Turn.publish

            def fail_after_insert(turn, scope, **kw):
                publish(turn, scope, **kw)
                if kw.get("answer"):
                    raise ValueError("injected rollback")

            with patch.object(Turn, "publish", fail_after_insert):
                trial("rollback_after_terminal", "invalid_candidate")
            server.delay = 0.8
            with patch.object(gateway, "timeout", 0.35):
                trial("timeout", "model_unknown")
            server.parts = ("回答", "是", "杭", "州", "。")
            server.delay = 1.8
            trial("long_stream", "done")
            server.delay = lease + 1
            trial("expired", "model_unknown")
            server.delay = 0
            trial("pipe_loss", "sandbox_unavailable")
    emit("PASS", shutdown=True)


if __name__ == "__main__":
    run()
