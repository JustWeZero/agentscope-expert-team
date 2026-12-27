"""Reproduce shared-root upgrade deadlocks and check a renewal waits for a save."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from time import monotonic, sleep
from uuid import uuid4

import psycopg
from versions import chat, emit, environment, lab, request

from app.scheduler import queue
from app.tasks.commands import _emit


def sibling(state, root, target):
    # The multi-agent planner is separate. Place one additional dispatch on this
    # real revision and let the normal scheduler lease it independently.
    with state.admin.transaction():
        sid, tid = state.admin.execute(
            """INSERT INTO task(scope_id,root_id,revision_no,resource_id,version)
               SELECT scope_id,root_id,revision_no,%s,%s FROM root_task WHERE root_id=%s
               RETURNING scope_id,task_id""",
            (int(target["resource_id"]), target["version"], int(root)),
        ).fetchone()
        state.admin.execute(
            "INSERT INTO attempt(scope_id,task_id,attempt_no) VALUES(%s,%s,1)",
            (sid, tid),
        )
        _emit(state.admin, sid, tid, 1, "task.submitted", "dispatch", "v1:1:0")


def claim(state, holder):
    offer = queue.scan(state.db, holder)
    assert offer
    ticket = queue.claim(state.db, holder, offer, timedelta(seconds=120))
    assert ticket and queue.apply(state.db, holder, ticket, "start")
    return ticket


def wait_for_locks(admin, sessions):
    deadline = monotonic() + 5
    pids = [db.info.backend_pid for db in sessions]
    while monotonic() < deadline:
        waiting = admin.execute(
            "SELECT count(*) FROM unnest(%s::integer[]) p WHERE cardinality(pg_blocking_pids(p))>0",
            (pids,),
        ).fetchone()[0]
        if waiting == len(pids):
            return
        sleep(0.01)
    raise AssertionError("the tested transactions did not reach the lock")


def exercise(state):
    holders = [lab.dual.slot(state.admin) for _ in range(2)]
    target, _ = chat.active(state, "chat", False)
    command = chat.command(state.user, target | {"mode": "chat"})
    root = request(state.user, "tasks", command, **{"Idempotency-Key": uuid4().hex})[
        "root_id"
    ]
    sibling(state, root, target)
    one, two = [claim(state, holder) for holder in holders]
    assert one.offer.message.task_id != two.offer.message.task_id
    assert one.offer.message.root_id == two.offer.message.root_id == root

    def check(db, ticket):
        assert queue.check(db, ticket.holder, ticket)

    def renew(db, ticket):
        assert queue.apply(db, ticket.holder, ticket, "renew")

    def execute(db, ticket):
        with queue.execution(db, ticket.holder, ticket) as scope:
            assert str(scope.scope_id) == ticket.offer.message.scope_id

    with (
        psycopg.connect(state.dsn, autocommit=True) as other,
        ThreadPoolExecutor(2) as pool,
    ):
        for action in (check, renew, execute):
            for _ in range(5):
                with state.admin.transaction():
                    state.admin.execute(
                        "SELECT FROM root_task WHERE root_id=%s FOR SHARE", (int(root),)
                    )
                    first = pool.submit(action, state.db, one)
                    second = pool.submit(action, other, two)
                    wait_for_locks(state.admin, [state.db, other])
                first.result(timeout=10)
                second.result(timeout=10)
            emit("siblings", action=action.__name__, rounds=5, workers=2, completed=10)
        with state.admin.transaction():
            state.admin.execute(
                "SELECT FROM task WHERE task_id=%s FOR UPDATE",
                (int(one.offer.message.task_id),),
            )
            blocked = pool.submit(renew, state.db, one)
            wait_for_locks(state.admin, [state.db])
        blocked.result(timeout=10)
        assert not queue.apply(state.db, two.holder, one, "renew")
        emit("renewal", waited_for_save=True, wrong_holder=False)


if __name__ == "__main__":
    with environment() as state:
        exercise(state)
    emit("PASS")
