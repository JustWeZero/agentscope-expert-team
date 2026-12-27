"""Exercise 0013 through 0019 on empty and populated databases in a disposable PostgreSQL cluster."""

import asyncio
import json
import runpy
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from functools import cache
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-11")]
from lab import ADMIN, MEMBER, slot
from peer import MODEL, provider

from app.catalog.presets import publish
from app.identity import Rejected
from app.models.broker import Broker, Connection
from app.models.gateway import Gateway
from app.scheduler import queue
from app.storage import migrate, scoped
from app.tasks.commands import submit
from app.tasks.queries import snapshot
from contracts.models import Prompt
from contracts.tasks import Submit
from tests.migration_checks import migration_names

cluster = runpy.run_path(str(ROOT / "tests/P1-04/cluster.py"))["cluster"]
TARGET = "0019_public_signup.sql"
TARGET_RELEASE = "f86c3771c376e924c80c09714c8487ac78bd6a31"
UNRESOLVED = ("sending", "transport_unknown")


def emit(case, **data):
    print(
        json.dumps(dict(utc=datetime.now(UTC).isoformat(), case=case, **data)),
        flush=True,
    )


@cache
def release_grants(name):
    return subprocess.check_output(
        ["git", "show", f"{TARGET_RELEASE}:db/{name}_grants.sql"],
        cwd=ROOT,
        encoding="utf8",
    )


def grants(db, *, legacy=False):
    for name in ("task", "scheduler", "checkpoint", "model", "runner"):
        if legacy and name == "task":
            db.execute(release_grants(name).split("-- 0015")[0])
        elif legacy and name == "runner":
            db.execute(release_grants(name).split("-- 0014")[0])
        elif legacy and name == "model":
            db.execute("""
                GRANT SELECT, UPDATE(scope_id) ON model_binding TO aet_scheduler;
                GRANT SELECT, INSERT(scope_id,task_id,attempt_no,lease_epoch,step_no,binding_ref,mode),
                    UPDATE(finished_at,outcome,provider_request_id,generation_id,input_tokens,output_tokens,first_ms,provider_ms)
                    ON model_call TO aet_scheduler
            """)
        else:
            db.execute(release_grants(name))


def claim(db, holder, seconds=120):
    offer = queue.scan(db, holder)
    assert offer
    ticket = queue.claim(db, holder, offer, timedelta(seconds=seconds))
    assert ticket and queue.apply(db, holder, ticket, "start")
    return ticket


def legacy(db, broker, route):
    with TemporaryDirectory() as tmp:
        for path in sorted(migrate.MIGRATIONS.glob("*.sql"))[:12]:
            (Path(tmp) / path.name).write_bytes(path.read_bytes())
        with patch.object(migrate, "MIGRATIONS", Path(tmp)):
            assert migrate.migrate(db)[-1] == "0012_reasoning.sql"
    grants(db, legacy=True)
    db.execute("""
        INSERT INTO organization DEFAULT VALUES;
        INSERT INTO principal(org_id,is_owner) VALUES (1,true),(1,false);
        INSERT INTO workspace(org_id,kind) VALUES(1,'public');
        INSERT INTO membership(org_id,workspace_id,principal_id) VALUES(1,1,1),(1,1,2);
        INSERT INTO queue_policy VALUES(1,1,true,20,20,'sandbox')
    """)
    expert = publish(db, ADMIN, broker, route, context_limit=2048)
    cases = {}

    def start(name, previous=None, seconds=120):
        holder = slot(db)
        body = Submit(
            command="submit",
            resource_id=str(expert.resource_id),
            version=1,
            message=name,
            conversation_id=previous.conversation_id if previous else None,
        )
        with scoped(db, ADMIN):
            receipt = submit(db, 1, body, uuid4().hex, True)
        ticket = claim(db, holder, seconds)
        assert ticket.offer.message.root_id == receipt.root_id
        cases[name] = ticket
        return receipt

    def call(name, step, usage=None, outcome="completed"):
        ticket = cases[name]
        task = int(ticket.offer.message.task_id)
        if step == 1:
            db.execute(
                "INSERT INTO step VALUES(1,%s,1,'root',1,sha256('legacy'))", (task,)
            )
        row = db.execute(
            """
            INSERT INTO model_call(scope_id,task_id,attempt_no,lease_epoch,step_no,binding_ref,mode)
            VALUES(1,%s,1,%s,%s,%s,'controlled') RETURNING request_id
        """,
            (task, int(ticket.offer.lease_epoch), step, expert.binding_ref),
        ).fetchone()
        if usage:
            db.execute(
                """
                UPDATE model_call SET outcome='completed',finished_at=clock_timestamp(),first_ms=1,
                  provider_request_id='provider-'||request_id, generation_id='generation-'||request_id,
                  input_tokens=%s,output_tokens=%s WHERE request_id=%s
            """,
                (*usage, row[0]),
            )
        elif outcome != "sending":
            db.execute(
                "UPDATE model_call SET outcome=%s,finished_at=clock_timestamp() WHERE request_id=%s",
                (outcome, row[0]),
            )

    def finish(name, path=None, failure=None):
        ticket = cases[name]
        task, epoch = int(ticket.offer.message.task_id), int(ticket.offer.lease_epoch)
        state = "failed" if failure else "done"
        with db.transaction():

            def event(kind):
                return db.execute(
                    """
                    INSERT INTO event(scope_id,task_id,attempt_no,lease_epoch,kind)
                    VALUES(1,%s,1,%s,%s) RETURNING event_id
                """,
                    (task, epoch, kind),
                ).fetchone()[0]

            if path:
                if path != "root":
                    db.execute(
                        "INSERT INTO step VALUES(1,%s,1,%s,1,sha256('other'))",
                        (task, path),
                    )
                key = f"data/{task}"
                db.execute(
                    "INSERT INTO stored_object VALUES(1,%s,%s,1,sha256('s'))",
                    (task, key),
                )
                db.execute(
                    "INSERT INTO object_ref VALUES(1,%s,1,%s,1,'state',%s)",
                    (task, path, key),
                )
                db.execute(
                    """
                    INSERT INTO checkpoint VALUES(1,%s,1,%s,1,%s,%s,1,sha256('m'),1,'legacy',%s)
                """,
                    (task, path, epoch, f"manifest/{task}", event("step.completed")),
                )
            if not failure:
                db.execute(
                    "INSERT INTO expert_output VALUES(1,%s,1,%s,'partial',NULL)",
                    (task, event("expert.delta")),
                )
            db.execute(
                "INSERT INTO expert_output VALUES(1,%s,1,%s,%s,%s)",
                (
                    task,
                    event("task." + state),
                    None if failure else name + "-answer",
                    failure,
                ),
            )
            db.execute(
                "UPDATE task SET state=%s,holder=NULL,due=NULL,claimed_at=NULL WHERE task_id=%s",
                (state, task),
            )
            db.execute(
                "UPDATE root_task SET state=%s WHERE root_id=%s",
                (state, int(ticket.offer.message.root_id)),
            )

    first = start("first")
    call("first", 1, (11, 2))
    finish("first", "root")
    second = start("second", first, seconds=0.5)
    call("second", 2, (30, 4))
    db.execute(
        "SELECT pg_sleep(greatest(0,extract(epoch FROM due-clock_timestamp()))) FROM task WHERE root_id=%s",
        (int(second.root_id),),
    )
    cases["second"] = claim(db, slot(db))
    assert cases["second"].offer.lease_epoch == "2"
    call("second", 3, (45, 5))
    call("second", 1, (22, 3))
    db.execute("""
        INSERT INTO event(scope_id,task_id,attempt_no,lease_epoch,kind)
        SELECT scope_id,task_id,attempt_no,lease_epoch,
               CASE step_no WHEN 2 THEN 'context.compacting' ELSE 'context.compacted' END
        FROM model_call WHERE step_no IN (2,3)
    """)
    db.execute(
        "INSERT INTO context_summary VALUES(1,%s,%s,'compact')",
        (int(second.root_id), int(first.root_id)),
    )
    finish("second", "root")
    for name, previous, path in (
        ("missing", second, None),
        ("wrong_path", None, "child"),
    ):
        start(name, previous)
        call(name, 1, (6, 1))
        finish(name, path)
    start("failed")
    call("failed", 1, outcome="rate_limited")
    finish("failed", failure="model_unavailable")
    for name in UNRESOLVED:
        start(name)
        call(name, 1, outcome=name)
    start("control")
    return cases


def old_rows(db):
    with db.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            SELECT scope_id,task_id,attempt_no,lease_epoch,step_no,binding_ref,mode,request_id,
                   started_at,finished_at,outcome,provider_request_id,generation_id,input_tokens,
                   output_tokens,first_ms,provider_ms FROM model_call ORDER BY task_id,step_no
        """).fetchall()


def reopen(db, cases, upgraded):
    def read(name):
        return snapshot(db, 1, int(cases[name].offer.message.root_id))

    db.execute("SET ROLE aet_tasks")
    with scoped(db, ADMIN):
        turn = read("second")
        assert turn.state == "done" and turn.answer == "second-answer"
        assert [item.answer for item in turn.history] == ["first-answer"]
        assert turn.context.used == 25 and turn.context.compressions == 1
        assert turn.context.cumulative == (122 if upgraded else 88), turn.context
        stats = (turn.stats.input_tokens, turn.stats.output_tokens)
        assert stats == ((97, 12) if upgraded else (22, 3)), stats
        assert read("failed").blocked.code == "model_unavailable"
        for name in ("missing", "wrong_path"):
            row = read(name)
            assert row.answer == name + "-answer"
            assert row.context.used == (None if upgraded else 7), row.context
            if name == "missing":
                assert row.context.cumulative == (129 if upgraded else 95), row.context
        assert read("transport_unknown").context.partial
        assert not db.execute(
            "SELECT has_table_privilege('model_call','SELECT')"
        ).fetchone()[0]
    with scoped(db, MEMBER):
        assert db.execute("SELECT count(*) FROM turn_stats").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM context_calls").fetchone() == (0,)
        try:
            read("second")
            raise AssertionError("member could read another member's conversation")
        except Rejected as exc:
            assert exc.status == 404
    db.execute("SET ROLE aet_runner")
    with scoped(db, ADMIN):
        assert db.execute("SELECT count(*) FROM turn_stats").fetchone()[0] > 0
    with scoped(db, MEMBER):
        assert db.execute("SELECT count(*) FROM model_call").fetchone() == (0,)
    db.execute("RESET ROLE")
    emit(
        "snapshot",
        database=db.info.dbname,
        upgraded=upgraded,
        history=len(turn.history),
        context=turn.context.model_dump(),
        stats=stats,
        member_status=404,
    )


def check_before(db, cases, rows):
    if not cases:
        assert db.execute("""
            SELECT to_regclass('schema_migrations'),to_regclass('model_call'),to_regclass('organization')
        """).fetchone() == (None, None, None)
        return
    assert db.execute("SELECT max(version) FROM schema_migrations").fetchone() == (12,)
    assert not db.execute("""
        SELECT 1 FROM information_schema.columns WHERE
            (table_name,column_name) IN (('model_call','purpose'),('checkpoint','request_id'),
                                          ('expert_output','final_request_id'))
    """).fetchone()
    assert old_rows(db) == rows
    reopen(db, cases, False)
    db.execute("SET ROLE aet_scheduler")
    with scoped(db, ADMIN):
        for name in UNRESOLVED:
            msg = cases[name].offer.message
            assert not db.execute(
                """
                INSERT INTO model_call(scope_id,task_id,attempt_no,lease_epoch,step_no,binding_ref,mode)
                VALUES(1,%s,1,1,1,%s,'controlled') ON CONFLICT DO NOTHING RETURNING request_id
            """,
                (int(msg.task_id), msg.binding_ref),
            ).fetchone()
    db.execute("RESET ROLE")


def interrupt(db):
    db.execute("""
        CREATE FUNCTION stop_upgrade() RETURNS event_trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF to_regclass('tool_call') IS NOT NULL THEN
                RAISE EXCEPTION 'injected failure' USING ERRCODE='P0013';
            END IF;
        END $$;
        CREATE EVENT TRIGGER stop_upgrade ON ddl_command_end WHEN TAG IN ('CREATE TABLE')
            EXECUTE FUNCTION stop_upgrade()
    """)
    try:
        migrate.migrate(db)
        raise AssertionError("migration did not reach fault injection")
    except psycopg.Error as exc:
        if exc.sqlstate != "P0013":
            raise
    db.execute("DROP EVENT TRIGGER stop_upgrade; DROP FUNCTION stop_upgrade()")


def check_links(db, cases, rows):
    assert old_rows(db) == rows
    assert not db.execute("""
        SELECT 1 FROM model_call WHERE revision_no<>1 OR call_path<>'root' OR request_no<>step_no
            OR purpose<>CASE WHEN step_no=1 THEN 'initial' ELSE 'summary' END
            OR input_hash IS NOT NULL OR response_hash IS NOT NULL OR retry_of IS NOT NULL OR retry_safe
    """).fetchone()
    linked = {int(cases[name].offer.message.task_id) for name in ("first", "second")}
    expected = [
        (row["task_id"], row["request_id"])
        for row in rows
        if row["task_id"] in linked and row["step_no"] == 1
    ]
    assert len(expected) == 2
    assert db.execute("""
        SELECT kind,request_id FROM event WHERE kind LIKE 'context.%' ORDER BY kind
    """).fetchall() == [("context.compacted", None), ("context.compacting", None)]
    checkpoints = db.execute("""
        SELECT task_id,request_id FROM checkpoint WHERE request_id IS NOT NULL ORDER BY task_id
    """).fetchall()
    assert checkpoints == expected
    assert db.execute("""
        SELECT task_id,final_request_id,kind FROM expert_output
        JOIN event USING(scope_id,task_id,attempt_no,event_id)
        WHERE final_request_id IS NOT NULL ORDER BY task_id
    """).fetchall() == [(*row, "task.done") for row in expected]
    reopen(db, cases, True)
    emit(
        "backfill",
        database=db.info.dbname,
        unchanged_requests=len(rows),
        final_links=len(expected),
        unknown_links=["missing", "wrong_path"],
        legacy_compression_events=2,
    )


async def replay(db, cases, rows, broker, peer):
    db.execute("SET ROLE aet_runner")
    gateway = Gateway(broker)

    async def send(name):
        ticket = cases[name]
        prompt = Prompt(step_no=1, request_no=1, purpose="initial", message=name)
        if name == "control":
            with scoped(db, ADMIN):
                task = int(ticket.offer.message.task_id)
                db.execute(
                    "INSERT INTO step VALUES(1,%s,1,'root',1,%s)",
                    (task, prompt.input_hash()),
                )
        return await gateway.call(db, ticket.holder, ticket, prompt, lambda _: None)

    before = len(peer.book)
    for name in UNRESOLVED:
        result = await send(name)
        assert result.outcome == "ledger_conflict", result.outcome
        assert result.request_id == next(
            r["request_id"] for r in rows if r["outcome"] == name
        )
    replay_posts = len(peer.book) - before
    assert not replay_posts
    control = await send("control")
    assert control.outcome == "completed", control.outcome
    assert [r["gateway"] for r in peer.book[before:]] == [str(control.request_id)]
    db.execute("RESET ROLE")
    assert [r for r in old_rows(db) if r["request_id"] != control.request_id] == rows
    emit(
        "replay",
        database=db.info.dbname,
        blocked=UNRESOLVED,
        replay_posts=replay_posts,
        control_posts=len(peer.book) - before,
    )


def exercise(config, admin, name, broker, route, peer):
    def connect(database):
        return psycopg.connect(**dict(config, dbname=database), autocommit=True)

    def clone(target, source):
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(target), sql.Identifier(source)
            )
        )

    clone(name, "template0")
    cases, rows = {}, []
    if name == "populated":
        with connect(name) as db:
            cases = legacy(db, broker, route)
            rows = old_rows(db)
            check_before(db, cases, rows)
    backup = name + "_backup"
    clone(backup, name)
    for database in (name, name + "_restored"):
        if database != name:
            clone(database, backup)
        with connect(database) as db:
            if database == name:
                interrupt(db)
            check_before(db, cases, rows)
            emit(
                "transaction_rollback" if database == name else "restore_backup",
                database=database,
                version=12 if cases else 0,
            )
            applied = migrate.migrate(db)
            assert len(applied) == (7 if cases else 19)
            assert applied[-7:] == [
                "0013_requests.sql",
                "0014_tools.sql",
                "0015_tool_display.sql",
                "0016_registration.sql",
                "0017_recovery.sql",
                "0018_activity.sql",
                TARGET,
            ]
            assert migrate.migrate(db) == []
            history = db.execute("SELECT count(*) FROM schema_migrations").fetchone()
            assert history == (19,)
            emit("upgrade", database=database, applied=applied, rerun=[])
            if cases:
                check_links(db, cases, rows)
            elif database == name:
                admin.execute(
                    "CREATE ROLE aet_tasks; CREATE ROLE aet_scheduler; CREATE ROLE aet_runner"
                )
            grants(db)
            assert db.execute("""
                SELECT has_table_privilege('aet_tasks','turn_stats','SELECT'),
                       has_table_privilege('aet_tasks','context_calls','SELECT'),
                       has_table_privilege('aet_tasks','model_call','SELECT'),
                       has_column_privilege('aet_runner','model_call','purpose','INSERT'),
                       has_column_privilege('aet_runner','model_call','purpose','UPDATE'),
                       has_column_privilege('aet_runner','model_call','request_id','INSERT')
            """).fetchone() == (True, True, False, True, False, False)
            if cases:
                asyncio.run(replay(db, cases, rows, broker, peer))


def main():
    if not __debug__:
        raise RuntimeError("requires Python assertions")
    source = migrate.MIGRATIONS
    release = migration_names(source)
    release = release[:release.index(TARGET) + 1]
    with (
        TemporaryDirectory() as temp,
        cluster() as config,
        psycopg.connect(**config, autocommit=True) as admin,
        provider("fixture") as peer,
    ):
        emit(
            "environment",
            command=".venv/Scripts/python.exe -B tests/P1-15/upgrade.py",
            python=sys.version.split()[0],
            postgres=admin.info.server_version,
            script_sha256=sha256(
                (migrate.MIGRATIONS / TARGET).read_text("utf8").encode()
            ).hexdigest(),
            fixture_sha256=sha256(
                Path(__file__).read_text("utf8").encode()
            ).hexdigest(),
        )
        route = Connection(
            ADMIN, uuid4(), peer.name, MODEL, "controlled", peer.endpoint, uuid4()
        )
        broker = Broker("controlled", [(route, SecretStr(peer.secret))])
        staged = Path(temp)
        for name in release:
            (staged / name).write_bytes((source / name).read_bytes())
        with patch.object(migrate, "MIGRATIONS", staged):
            for name in ("fresh", "populated"):
                exercise(config, admin, name, broker, route, peer)
    emit("PASS")


if __name__ == "__main__":
    main()
