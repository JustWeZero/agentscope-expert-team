"""Exercise the dispatch policy against isolated PostgreSQL with real service roles."""

import json
import runpy
import time
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.identity import Rejected
from app.scheduler import queue
from app.storage import Scope, scoped
from app.storage.migrate import migrate
from app.tasks import commands
from contracts.tasks import Cancel, Submit

ROOT = Path(__file__).resolve().parents[2]
CLUSTER = ROOT / "tests/P1-06/cluster.py"
PUBLIC = Scope(1, 1, 1, 1)
PERSONAL = Scope(2, 1, 2, 1)
LEASE = timedelta(seconds=15)


def emit(case, **values):
    print(json.dumps(dict(case=case, **values), default=str), flush=True)


def login_role(db, dsn, service):
    name = f"aet_{service}"
    password = uuid4().hex
    db.execute(
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOBYPASSRLS").format(
            sql.Identifier(name), sql.Literal(password)
        )
    )
    grant = "task_grants.sql" if service == "tasks" else "scheduler_grants.sql"
    db.execute((ROOT / "db" / grant).read_text(encoding="utf8"))
    if service == "scheduler":
        db.execute((ROOT / "db/checkpoint_grants.sql").read_text(encoding="utf8"))
    return psycopg.connect(
        make_conninfo(dsn, user=name, password=password), autocommit=True
    )


def seed(db):
    db.execute("""
        INSERT INTO organization DEFAULT VALUES;
        INSERT INTO principal(org_id,is_owner) VALUES (1,true);
        INSERT INTO workspace(org_id,kind,personal_owner)
            VALUES (1,'public',NULL),(1,'personal',1);
        INSERT INTO membership(org_id,workspace_id,principal_id) VALUES (1,1,1),(1,2,1);
        INSERT INTO queue_policy(org_id,workspace_id,enabled,queue_limit,run_limit,isolation,priority)
            VALUES (1,1,true,2,1,'probe',0),(1,2,true,2,1,'probe',10);
        INSERT INTO resource(scope_id,kind,name)
            VALUES (1,'agent','basic'),(2,'agent','basic'),(1,'agent','expert'),(1,'model','fake');
        INSERT INTO resource_version(scope_id,resource_id,version,content_hash,binding_ref)
            SELECT scope_id,resource_id,1,sha256('test'),gen_random_uuid() FROM resource;
        INSERT INTO model_binding(scope_id,resource_id,version,binding_ref,model_id,model_version,mode)
            SELECT scope_id,resource_id,version,binding_ref,4,1,'live'
            FROM resource_version WHERE (scope_id,resource_id)=(1,3);
    """)


def register(db, pool=None, *, expert=False):
    holder = uuid4()
    db.execute(
        """INSERT INTO executor(holder,token_hash,v,capability,isolation,expires_at,pool_id,slot_id,agent_ready)
           VALUES (%s,sha256(%s),1,'direct',%s,clock_timestamp()+interval '2 minutes',%s,%s,%s)""",
        (
            holder,
            holder.bytes,
            "sandbox" if pool else "probe",
            pool,
            uuid4() if pool else None,
            expert,
        ),
    )
    return holder


def submit(db, scope, resource, key, expected_error=None):
    try:
        with scoped(db, scope):
            result = commands.submit(
                db,
                scope.scope_id,
                Submit(
                    command="submit",
                    resource_id=str(resource),
                    version=1,
                    message="exercise queue policy",
                ),
                key,
                True,
            )
    except Rejected as exc:
        assert (exc.status, exc.code) == expected_error
        return None
    assert expected_error is None
    return result


def status(db, workspace):
    return db.execute(
        """SELECT queued,oldest_queued_age,ready_to_dispatch,awaiting_takeover,running,
                  healthy_basic_slots,idle_basic_slots,healthy_agent_slots,idle_agent_slots
           FROM scheduler_queue_status WHERE org_id=1 AND workspace_id=%s""",
        (workspace,),
    ).fetchone()


def assert_offer(db, holder, root):
    offer = queue.scan(db, holder)
    assert offer is not None and offer.message.root_id == root.root_id
    return offer


def start(db, holder, offer, duration=LEASE):
    ticket = queue.claim(db, holder, offer, duration)
    assert ticket and queue.apply(db, holder, ticket, "start")
    return ticket


def priority_and_quota(owner, tasks, scheduler):
    a, b = register(owner), register(owner)
    low = [submit(tasks, PUBLIC, 1, uuid4().hex) for _ in range(2)]
    high = [submit(tasks, PERSONAL, 2, uuid4().hex) for _ in range(2)]
    for scope in (PUBLIC, PERSONAL):
        submit(tasks, scope, scope.scope_id, uuid4().hex, (429, "queue_full"))
        queued, age, *counts = status(scheduler, scope.workspace_id)
        assert queued == 2 and age > timedelta() and counts == [2, 0, 0, 2, 2, 0, 0]

    first = assert_offer(scheduler, a, high[0])
    assert assert_offer(scheduler, b, high[0]) == first
    one = start(scheduler, a, first)
    assert queue.claim(scheduler, b, first, LEASE) is None
    assert status(scheduler, 2)[2:] == (1, 0, 1, 2, 1, 0, 0)

    # Close new admissions after the old work was accepted. The other space
    # still has a free run slot, even though the priority space is at its cap.
    owner.execute("UPDATE queue_policy SET enabled=false WHERE workspace_id=1")
    submit(tasks, PUBLIC, 1, uuid4().hex, (409, "admission_closed"))
    two = start(scheduler, b, assert_offer(scheduler, b, low[0]))
    assert queue.scan(scheduler, a) is None and queue.scan(scheduler, b) is None
    assert queue.apply(scheduler, b, two, "finish")
    three = start(scheduler, b, assert_offer(scheduler, b, low[1]))
    assert queue.apply(scheduler, a, one, "finish")
    four = start(scheduler, a, assert_offer(scheduler, a, high[1]))
    assert queue.apply(scheduler, b, three, "finish")
    assert queue.apply(scheduler, a, four, "finish")
    assert status(scheduler, 1)[:5] == status(scheduler, 2)[:5] == (0, None, 0, 0, 0)
    emit(
        "priority_and_quota",
        dispatch_order=[x.root_id for x in (high[0], low[0], low[1], high[1])],
        overflow_status=429,
        admission_closed_status=409,
    )


def compatible_pools(owner, tasks, scheduler):
    pool_a, pool_b = uuid4(), uuid4()
    owner.execute(
        "UPDATE queue_policy SET enabled=true,isolation='sandbox',pool_id=%s WHERE workspace_id=1",
        (pool_a,),
    )
    basic = register(owner, pool_a)
    b = register(owner, pool_b, expert=True)
    submit(tasks, PUBLIC, 3, uuid4().hex, (503, "executor_unavailable"))
    assert status(scheduler, 1)[5:] == (1, 1, 0, 0)
    a = register(owner, pool_a, expert=True)
    assert status(scheduler, 1)[5:] == (1, 1, 1, 1)
    key = uuid4().hex
    root = submit(tasks, PUBLIC, 3, key)
    assert queue.scan(scheduler, basic) is None and queue.scan(scheduler, b) is None
    offer = assert_offer(scheduler, a, root)
    owner.execute("UPDATE queue_policy SET pool_id=%s WHERE workspace_id=1", (pool_b,))
    assert queue.claim(scheduler, a, offer, LEASE) is None
    assert assert_offer(scheduler, b, root) == offer
    ticket = start(scheduler, b, offer, timedelta(seconds=4))
    message = offer.message
    with queue.execution(scheduler, b, ticket) as valid_scope:
        assert valid_scope == PUBLIC
    assert queue.check(scheduler, b, ticket) is not None
    assert queue.read_checkpoint(scheduler, b, ticket, "root") == (PUBLIC, None)
    owner.execute("UPDATE queue_policy SET pool_id=%s WHERE workspace_id=1", (pool_a,))

    assert queue.check(scheduler, b, ticket) is None
    assert not queue.apply(scheduler, b, ticket, "renew")
    try:
        with queue.execution(scheduler, b, ticket):
            raise AssertionError("incompatible execution reached the runner")
    except PermissionError:
        pass
    try:
        queue.read_checkpoint(scheduler, b, ticket, "root")
        raise AssertionError("incompatible execution read checkpoint metadata")
    except PermissionError:
        pass
    due, alive = owner.execute(
        "SELECT due,due>clock_timestamp() FROM task WHERE (scope_id,task_id)=(1,%s)",
        (int(message.task_id),),
    ).fetchone()
    assert alive and queue.scan(scheduler, a) is None
    deadline = time.monotonic() + 6
    while owner.execute("SELECT clock_timestamp()<%s", (due,)).fetchone()[0]:
        assert time.monotonic() < deadline, "original lease failed to expire"
        time.sleep(0.025)
    assert status(scheduler, 1)[2:5] == (0, 1, 0)
    recovery = assert_offer(scheduler, a, root)
    resumed = start(scheduler, a, recovery)
    assert recovery.message == message and recovery.lease_epoch == "2"
    assert not queue.apply(scheduler, b, ticket, "finish")

    timings = scheduler.execute(
        """SELECT lease_epoch,eligible_at,transmitted_at,claimed_at,started_at
           FROM scheduler_dispatch_timing WHERE org_id=1 AND workspace_id=1 AND task_id=%s
           ORDER BY lease_epoch""",
        (int(message.task_id),),
    ).fetchall()
    assert len(timings) == 2 and timings[1][:2] == (2, due)
    for lease_epoch, eligible, transmitted, claimed, started in timings:
        assert eligible <= transmitted <= claimed <= started
        emit(
            "dispatch_timing",
            lease_epoch=lease_epoch,
            wait_ms=(transmitted - eligible).total_seconds() * 1000,
            claim_ms=(claimed - transmitted).total_seconds() * 1000,
            start_ms=(started - claimed).total_seconds() * 1000,
        )

    # Revoke the member before expiry, then expire the last compatible slot.
    owner.execute("UPDATE membership SET enabled=false WHERE scope_id=1")
    assert queue.check(scheduler, a, resumed) is None
    assert not queue.apply(scheduler, a, resumed, "renew")
    owner.execute("UPDATE membership SET enabled=true WHERE scope_id=1")
    owner.execute(
        "UPDATE executor SET expires_at=clock_timestamp() WHERE holder=%s", (a,)
    )
    assert status(scheduler, 1)[7:] == (0, 0)
    submit(tasks, PUBLIC, 3, uuid4().hex, (503, "executor_unavailable"))
    assert submit(tasks, PUBLIC, 3, key) == root
    with scoped(tasks, PUBLIC):
        assert commands.receipt_by_id(tasks, 1, root.receipt_id) == root
        assert (
            commands.cancel(
                tasks,
                1,
                int(root.root_id),
                Cancel(
                    command="cancel",
                    task_id=message.task_id,
                    attempt_no=message.attempt_no,
                    revision_no=message.revision_no,
                    stop_epoch=message.stop_epoch,
                ),
                uuid4().hex,
            ).root_id
            == root.root_id
        )
    assert (
        queue.consume_cancels(scheduler) == 1 and queue.consume_cancels(scheduler) == 0
    )
    assert not queue.apply(scheduler, a, resumed, "finish")
    assert queue.scan(scheduler, b) is None
    assert status(scheduler, 1)[:5] == (0, None, 0, 0, 0)
    assert owner.execute("SELECT count(*) FROM model_call").fetchone() == (0,)
    emit(
        "compatible_pools",
        incompatible_status=503,
        stale_ticket_rejected=True,
        revoked_member_rejected=True,
        replay_unchanged=True,
        cancellation_consumed_once=True,
    )


def role_boundaries(tasks, scheduler):
    for db, statement in (
        (tasks, "SELECT * FROM scheduler_queue_status"),
        (tasks, "SELECT * FROM scheduler_dispatch_timing"),
        (tasks, "SELECT * FROM executor"),
        (scheduler, "UPDATE queue_policy SET priority=100"),
        (scheduler, "UPDATE queue_policy SET pool_id=NULL"),
    ):
        try:
            db.execute(statement)
            raise AssertionError("restricted SQL was accepted")
        except psycopg.errors.InsufficientPrivilege:
            pass
    emit("roles", denied_queries=5)


def main():
    assert __debug__
    with (
        runpy.run_path(str(CLUSTER))["cluster"]() as dsn,
        psycopg.connect(dsn, autocommit=True) as owner,
    ):
        applied = migrate(owner)
        assert "0032_dispatch_policy.sql" in applied and migrate(owner) == []
        seed(owner)
        with (
            login_role(owner, dsn, "tasks") as tasks,
            login_role(owner, dsn, "scheduler") as scheduler,
        ):
            role_boundaries(tasks, scheduler)
            priority_and_quota(owner, tasks, scheduler)
            compatible_pools(owner, tasks, scheduler)
    emit("summary", status="PASS")


if __name__ == "__main__":
    main()
