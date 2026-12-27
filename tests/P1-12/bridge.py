"""Exercise both contracts on an authenticated P1-10 slot, without an agent loop."""

import asyncio
import base64
import hashlib
import json
import os
import runpy
import sys
import time
from contextlib import closing
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
# Use the P1-03 storage fixture before P1-08 imports its own cluster helper.
storage = runpy.run_path(str(HERE / "lab.py"))
sys.path.insert(0, str(HERE.parent / "P1-10"))
import lab_env
from isolation import FILE, bound, encoded, open_box, record
from lab_env import Actor, User, emit, final, inventory, live, scheduler, sources, start

from app.catalog.presets import publish
from app.checkpoints import Checkpoints, State, Store
from app.models.broker import Broker, Connection
from app.models.gateway import Gateway
from app.scheduler.queue import apply, execution
from app.storage import Scope, migrate
from contracts.models import Prompt
from contracts.worker import Ticket


def upgrade(db):
    with TemporaryDirectory() as tmp:
        for script in sorted(migrate.MIGRATIONS.glob("*.sql"))[:5]:
            (Path(tmp) / script.name).write_bytes(script.read_bytes())
        with patch.object(migrate, "MIGRATIONS", Path(tmp)):
            assert len(migrate.migrate(db)) == 5
    accounts = live.fixture.seed(db, emit)
    for name in ["checkpoint_upload", "model_call"]:
        db.execute(f"""CREATE FUNCTION stop_ddl() RETURNS event_trigger LANGUAGE plpgsql AS $$
            BEGIN IF to_regclass('public.{name}') IS NOT NULL THEN RAISE EXCEPTION 'abort'; END IF; END $$;
            CREATE EVENT TRIGGER stop_ddl ON ddl_command_end WHEN TAG IN ('CREATE TABLE')
            EXECUTE FUNCTION stop_ddl()""")
        try:
            migrate.migrate(db)
            raise AssertionError("expected migration rollback")
        except psycopg.errors.RaiseException as exc:
            row = db.execute("""SELECT max(version),to_regclass('checkpoint_upload'),to_regclass('model_call'),
                (SELECT count(*) FROM resource_version) FROM schema_migrations""").fetchone()
            assert row == (5, None, None, 3)
            emit("upgrade_rollback", after=name, sqlstate=exc.sqlstate, retained=row)
        db.execute("DROP EVENT TRIGGER stop_ddl; DROP FUNCTION stop_ddl()")
    applied = migrate.migrate(db)
    assert applied == [
        "0006_checkpoints.sql",
        "0007_models.sql",
        "0008_expert.sql",
        "0009_turns.sql",
        "0010_conversations.sql",
        "0011_context.sql",
        "0012_reasoning.sql",
        "0013_requests.sql",
        "0014_tools.sql",
        "0015_tool_display.sql",
        "0016_registration.sql",
        "0017_recovery.sql",
        "0018_activity.sql",
        "0019_public_signup.sql",
    ] and not migrate.migrate(db)
    emit(
        "upgraded",
        applied=applied,
        rerun=[],
        postgres=db.execute("SHOW server_version").fetchone()[0],
    )
    return accounts


class Slot(Actor):
    extra_args = (
        "--agent-image",
        (ROOT / f"deploy/runner/offline/runner-{lab_env.ARCH}.id").read_text().strip(),
    )

    def call(self, op, **params):
        # An empty poll is permitted (e.g. SKIP LOCKED). Never replay a ticket,
        # a failed command, or a model request.
        until = time.monotonic() + 5
        while True:
            result = super().call(op, **params)
            if op != "claim" or result is not None:
                return result
            emit("empty_poll", holder=self.holder)
            assert time.monotonic() < until
            time.sleep(0.05)


def exercise(db, service, conn, user, store, peer):
    owner = Scope(1, 1, 1, 1)
    route = Connection(
        owner,
        uuid4(),
        peer.name,
        "deepseek-flash",
        "controlled",
        peer.endpoint,
        uuid4(),
    )
    broker = Broker("controlled", [(route, SecretStr(peer.secret))])
    expert = publish(db, owner, broker, route)
    user.resource = str(expert.resource_id)
    assert expert.version == 1
    gateway = Gateway(broker)
    times = []
    with scheduler(service, 120, 35) as login, Slot(login) as worker:
        holder = UUID(worker.holder)

        def claim(label):
            receipt = user.submit(label)
            wire = bound(db, worker, receipt)
            ticket = Ticket.model_validate_json(json.dumps(wire))
            assert not apply(conn, holder, ticket, "finish")
            try:
                with execution(conn, uuid4(), ticket):
                    raise AssertionError("wrong holder")
            except PermissionError:
                pass
            return receipt, wire, ticket, Checkpoints(conn, holder, ticket, store)

        def prompt(step):
            return Prompt(
                step_no=step, request_no=step, purpose="summary", message="Reply OK."
            )

        def ask(ticket, step, receive=lambda _: None):
            return asyncio.run(
                gateway.call(
                    conn,
                    holder,
                    ticket,
                    prompt(step),
                    receive,
                )
            )

        payload = b"." * 65536
        for i in range(5):
            receipt, wire, ticket, cp = claim(f"bridge-{i}")
            handle, _ = open_box(worker, wire)
            original = record(worker, handle, payload)
            data = base64.b64decode(
                worker.call("read", handle=handle, path=FILE), validate=True
            )
            assert cp.begin(1, prompt(1).input_hash())
            result = ask(ticket, 1)
            assert result.outcome == "completed"
            state = State(
                context={
                    "request_id": str(result.request_id),
                    "summary": result.response.content[0].text,
                },
                results={},
                pending=[],
                watermark=i,
            )
            assert cp.save(1, {FILE: data}, state, request_id=result.request_id)
            worker.call("release", handle=handle)
            assert not inventory("released")
            t0 = time.perf_counter_ns()
            restored = cp.restore()
            pin = restored.file_version(FILE).model_dump(mode="json")
            t1 = time.perf_counter_ns()
            fresh, info = open_box(
                worker, wire, pin=pin, data=encoded(restored.files[FILE])
            )
            t2 = time.perf_counter_ns()
            assert restored.state == state and pin == original
            assert info["restored"]["sha256"] == pin["sha256"]
            assert worker.call("read", handle=fresh, path=FILE) == encoded(data)
            assert not cp.begin(1, prompt(1).input_hash())
            assert not apply(conn, holder, ticket, "finish")
            assert cp.begin(2, hashlib.sha256(b"non-model").digest())
            assert cp.save(2, {FILE: data}, state)
            assert ask(ticket, 2).outcome == "step_closed" and len(peer.book) == i + 1
            worker.call("release", handle=fresh)
            user.cancel(receipt)
            worker.deny("renew", ticket=wire)
            try:
                cp.restore()
                raise AssertionError("stopped ticket")
            except PermissionError:
                pass
            times.append((t2 - t0) / 1e6)
            emit(
                "bridge",
                trial=i,
                ns=[t0, t1, t2],
                ms=times[-1],
                bytes=len(data),
                sha256=pin["sha256"],
                restored=info["restored"],
                model=str(result.request_id),
                calls=len(peer.book),
                step_2_model_calls=0,
                probe_finish=False,
                cancelled_read=False,
            )
        for reason in ("missing_done", "revoked"):
            receipt, wire, ticket, cp = claim("block-" + reason)
            assert cp.begin(1, prompt(1).input_hash())
            peer.scenario = "missing_done" if reason == "missing_done" else "ok"

            def premature(_, cp=cp):
                try:
                    cp.save(
                        1, {}, State(context={}, results={}, pending=[], watermark=0)
                    )
                    raise AssertionError("published an unfinished generation")
                except psycopg.errors.CheckViolation as exc:
                    emit("blocked", reason="sending", sqlstate=exc.sqlstate)

            result = ask(ticket, 1, premature)
            if reason == "revoked":
                assert result.outcome == "completed"
                db.execute(
                    "UPDATE model_binding SET revoked_at=clock_timestamp() WHERE binding_ref=%s",
                    (expert.binding_ref,),
                )
            else:
                assert result.outcome == "missing_terminal" and result.response is None
            try:
                cp.save(1, {}, State(context={}, results={}, pending=[], watermark=0))
                raise AssertionError("invalid publication")
            except psycopg.errors.CheckViolation as exc:
                emit(
                    "blocked",
                    reason=reason,
                    sqlstate=exc.sqlstate,
                    task=ticket.offer.message.task_id,
                )
            assert not apply(conn, holder, ticket, "finish")
            user.cancel(receipt)
            worker.deny("renew", ticket=wire)
    counts = db.execute("""SELECT (SELECT count(*) FROM checkpoint),
        (SELECT count(*) FROM event WHERE kind='step.completed'),
        (SELECT count(*) FROM outbox WHERE action='step.next'),
        (SELECT count(*) FROM outbox WHERE action='step.next' AND consumed_at IS NULL),
        (SELECT count(*) FROM model_call),
        (SELECT count(*) FROM task WHERE state<>'cancelled' OR holder IS NOT NULL)""").fetchone()
    assert counts == (10, 10, 10, 0, 7, 0) and len(peer.book) == 7
    emit(
        "reconciled",
        counts=counts,
        peer=peer.book,
        ms=[min(times), median(times), max(times)],
    )


def main():
    assert __debug__
    peer = runpy.run_path(str(HERE.parent / "P1-11/peer.py"))
    lab_env.OUT = HERE / ".runtime" / lab_env.POOL
    lab_env.lab.OUT = lab_env.OUT
    versions = start()
    emit(
        "bridge_entry",
        command="python tests/P1-12/bridge.py",
        sources={
            p.relative_to(ROOT).as_posix(): hashlib.sha256(
                p.read_text("utf8").encode()
            ).hexdigest()
            for p in (
                Path(__file__).resolve(),
                HERE / "lab.py",
                HERE.parent / "P1-11/peer.py",
            )
        },
    )
    try:
        with storage["cluster"](), storage["db"]() as db:
            accounts = upgrade(db)
            dsn = make_conninfo(
                host="127.0.0.1",
                port=os.environ["TEST_PG"],
                dbname="postgres",
                user="postgres",
                password=os.environ["POSTGRES_PASSWORD"],
            )
            auth = live.fixture.role(
                db, dsn, "aet_identity", "identity_grants.sql", emit
            )
            tasks = live.fixture.role(db, dsn, "aet_tasks", "task_grants.sql", emit)
            service = live.dispatch["scheduler_role"](db, dsn, tasks, emit)
            for grant in ("checkpoint", "model"):
                db.execute((ROOT / "db" / f"{grant}_grants.sql").read_text("utf8"))
            db.execute("INSERT INTO queue_policy VALUES(1,1,true,16,3,'sandbox')")
            with psycopg.connect(tasks, autocommit=True) as api:
                for name in (
                    "model_call",
                    "model_binding",
                    "checkpoint_upload",
                    "checkpoint",
                    "operation",
                    "verification",
                    "intent",
                ):
                    assert not api.execute(
                        "SELECT has_table_privilege(%s,'SELECT,INSERT,UPDATE,DELETE')",
                        (name,),
                    ).fetchone()[0]
                emit("private_tables_denied", role="aet_tasks", tables=7)
            with (
                live.control(auth, tasks, emit) as base,
                psycopg.connect(service, autocommit=True) as conn,
                peer["provider"]("A") as provider,
            ):
                user = User(base, accounts, "owner")
                with closing(user.client):
                    exercise(
                        db,
                        service,
                        conn,
                        user,
                        Store(storage["client"](), os.environ["TEST_P112_BUCKET"]),
                        provider,
                    )
        assert versions == sources()
    finally:
        final()
    emit("PASS", shutdown=True)


if __name__ == "__main__":
    main()
