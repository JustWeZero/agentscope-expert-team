"""P1-15a ledger tests. Real PostgreSQL, lease gates and HTTP, no tool execution."""

import asyncio
import json
import os
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4

import psycopg
from agentscope.message import AssistantMsg, UserMsg
from agentscope.state import AgentState
from psycopg import sql
from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-13/compat"), str(ROOT / "tests/P1-11")]
from lab import ADMIN, lab, slot, start
from peer import peer

from app.catalog.presets import publish
from app.checkpoints import Checkpoints, State
from app.gateway import Turn, verified_state
from app.models.broker import Broker, Connection
from app.models.gateway import Gateway
from app.scheduler import queue
from app.storage import scoped
from app.tasks.queries import snapshot
from contracts.models import Prompt
from contracts.worker import Ticket


def emit(case, **data):
    print(
        json.dumps(dict(utc=datetime.now(UTC), case=case, **data), default=str),
        flush=True,
    )


class Objects(dict):
    """Match the store's digest and length checks without sharing an object service."""

    def put(self, key, data):
        assert key not in self
        self[key] = data

    def get(self, key, digest, size):
        data = self[key]
        assert len(data) == size and sha256(data).hexdigest() == digest
        return data


@contextmanager
def denied(error):
    try:
        yield
    except error:
        return
    raise AssertionError("invalid write succeeded")


def reply(expert, request_id, prompt, text):
    assistant = AssistantMsg(name=expert.name, content=text)
    state = AgentState(
        context=[UserMsg(name="user", content=prompt.message), assistant]
    )
    state.reply_id = assistant.id
    return verified_state(
        {
            "kind": "candidate",
            "reply_id": assistant.id,
            "text": text,
            "agent_state": state.model_dump(mode="json"),
        },
        expert,
        request_id,
        prompt.message,
        text,
        1,
    )


def ask(gateway, db, ticket, prompt):
    return asyncio.run(gateway.call(db, ticket.holder, ticket, prompt, lambda _: None))


def compete(first, second):
    barrier = Barrier(2)

    def run(fn):
        barrier.wait(timeout=10)
        return fn()

    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(run, fn) for fn in (first, second)]
        return [job.result() for job in jobs]


def reclaim(admin, db, other, old):
    admin.execute(
        "SELECT pg_sleep(greatest(0,extract(epoch FROM due-clock_timestamp()))) FROM task WHERE task_id=%s",
        (int(old.offer.message.task_id),),
    )
    a, b = slot(admin), slot(admin)
    offer = queue.scan(db, a)
    assert offer and offer.message.task_id == old.offer.message.task_id
    duration = timedelta(seconds=60)
    claims = compete(
        lambda: queue.claim(db, a, offer, duration),
        lambda: queue.claim(other, b, offer, duration),
    )
    (new,) = [ticket for ticket in claims if ticket]
    assert int(new.offer.lease_epoch) == int(old.offer.lease_epoch) + 1
    assert queue.apply(db, new.holder, new, "start")
    return new


def broker(route, secret):
    return Broker("controlled", [(route, SecretStr(secret))])


def crash_worker():
    # All configuration, including synthetic secrets, travels over an anonymous pipe.
    data = json.load(sys.stdin)
    route = Connection(
        ADMIN,
        UUID(data["ref"]),
        "controlled",
        data["model"],
        "controlled",
        data["endpoint"],
        UUID(data["version"]),
    )

    def stop(event, *_):
        if event == "response":
            os._exit(71)

    gateway = Gateway(broker(route, data["secret"]), audit=stop)
    with psycopg.connect(data["dsn"], password=data["password"], autocommit=True) as db:
        ask(
            gateway,
            db,
            Ticket.model_validate_json(data["ticket"]),
            Prompt.model_validate_json(data["prompt"]),
        )
    raise AssertionError("worker did not issue a POST")


def crashed(fixture, expert, gateway, route, server, other):
    admin, _, db = fixture
    before = len(server.book)
    holder, old = start(*fixture, ADMIN, expert, duration=8)
    cp = Checkpoints(db, holder, old, Objects())
    summary = Prompt(step_no=1, request_no=16, purpose="summary", message="compress")
    assert cp.begin(1, summary.input_hash())
    sr = ask(gateway, db, old, summary)
    assert sr.outcome == "completed"
    state = State(
        context={"request_id": str(sr.request_id), "summary": server.text},
        pending=[],
        results={},
        watermark=1,
    )
    assert cp.save(1, {}, state, request_id=sr.request_id)
    prompt = Prompt(
        step_no=2,
        request_no=17,
        purpose="initial",
        message="synthetic",
        summary=server.text,
    )
    assert cp.begin(2, prompt.input_hash())
    inputs = {
        "ref": route.ref,
        "model": route.model,
        "endpoint": route.endpoint,
        "version": route.credential_version,
        "secret": server.secret,
        "dsn": db.info.dsn,
        "password": db.info.password,
        "ticket": old.model_dump_json(),
        "prompt": prompt.model_dump_json(),
    }
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", __file__, "--crash"],
        input=json.dumps(inputs, default=str),
        text=True,
        timeout=25,
        check=False,
    )
    assert proc.returncode == 71
    task = int(old.offer.message.task_id)
    rid, outcome = admin.execute(
        "SELECT request_id,outcome FROM model_call WHERE task_id=%s AND request_no=17",
        (task,),
    ).fetchone()
    assert outcome == "sending" and str(rid) == server.book[-1]["gateway"]
    new = reclaim(admin, db, other, old)
    replay = ask(gateway, other, new, prompt)
    assert replay.outcome == "already_registered" and replay.request_id == rid
    assert not replay.response
    assert ask(gateway, db, old, prompt).outcome == "execution_revoked"
    retry = prompt.model_copy(update={"retry_of": rid, "request_no": 18})
    assert ask(gateway, db, new, retry).outcome == "ledger_conflict"
    with denied(psycopg.errors.CheckViolation), scoped(db, ADMIN):
        db.execute(
            """UPDATE model_call SET outcome='completed',finished_at=clock_timestamp(),
                   generation_id='stale',first_ms=1 WHERE request_id=%s""",
            (rid,),
        )
    assert len(server.book) == before + 2
    assert admin.execute(
        "SELECT outcome FROM model_call WHERE request_id=%s", (rid,)
    ).fetchone() == ("sending",)
    with scoped(fixture[1], ADMIN):
        view = snapshot(fixture[1], 1, int(new.offer.message.root_id))
    assert view.context.partial and view.context.cumulative == 8 and view.answer is None
    emit(
        "partial_turn", stats=view.stats.model_dump(), context=view.context.model_dump()
    )
    assert view.stats.input_tokens is None and view.stats.output_tokens is None
    emit(
        "process_exit_after_response",
        exit=proc.returncode,
        request=rid,
        outcome=outcome,
        claimers=2,
        winners=1,
        posts=2,
        summary=sr.request_id,
        replay_posts=0,
        stale_completion=False,
        partial=True,
    )


def multiple(fixture, expert, gateway, server, other):
    admin, tasks, db = fixture
    holder, old = start(*fixture, ADMIN, expert, duration=2)
    store = Objects()
    cp = Checkpoints(db, holder, old, store)
    first = Prompt(step_no=1, request_no=5, purpose="initial", message="synthetic")
    assert cp.begin(first.step_no, first.input_hash())
    results = compete(
        lambda: ask(gateway, db, old, first), lambda: ask(gateway, other, old, first)
    )
    assert {r.outcome for r in results} == {"completed", "already_registered"}
    assert results[0].request_id == results[1].request_id and len(server.book) == 1
    rid = results[0].request_id
    for change in (
        {"purpose": "summary"},
        {"message": "changed"},
        {"step_no": 4},
        {"request_no": 8},
        {"request_no": 9, "retry_of": rid},
    ):
        assert (
            ask(gateway, db, old, first.model_copy(update=change)).outcome
            == "ledger_conflict"
        )
    turn = Turn(db, holder, old, gateway.broker)
    with denied(PermissionError), turn.authorized() as scope:
        turn.publish(scope, answer=server.text, request_id=rid)
    with denied(psycopg.errors.CheckViolation):
        cp.save(1, {}, reply(expert, rid, first, "forged"), request_id=rid)
    assert cp.save(1, {}, reply(expert, rid, first, server.text), request_id=rid)
    assert (
        ask(gateway, db, old, first.model_copy(update={"request_no": 6})).outcome
        == "step_closed"
    )
    new = reclaim(admin, db, other, old)
    with denied(PermissionError):
        cp.begin(2, sha256(b"stale").digest())
    with denied(PermissionError), turn.authorized() as scope:
        turn.publish(scope, answer=server.text, request_id=rid)
    cp = Checkpoints(db, new.holder, new, store)
    turn = Turn(db, new.holder, new, gateway.broker)
    assert cp.restore().state.context["request_id"] == str(rid)
    replay = ask(gateway, db, new, first)
    assert replay.outcome == "already_registered" and replay.request_id == rid
    assert len(server.book) == 1
    assert cp.begin(2, sha256(b"non-model").digest())
    assert cp.save(2, {}, State(context={}, pending=[], results={}, watermark=2))
    summary = Prompt(step_no=3, request_no=6, purpose="summary", message="compress")
    assert cp.begin(3, summary.input_hash())
    sr = ask(gateway, db, new, summary)
    assert sr.outcome == "completed"
    state = State(
        context={"request_id": str(sr.request_id), "summary": server.text},
        pending=[],
        results={},
        watermark=3,
    )
    assert cp.save(3, {}, state, request_id=sr.request_id)
    with denied(PermissionError), turn.authorized() as scope:
        turn.publish(scope, answer=server.text, request_id=sr.request_id)
    last = Prompt(step_no=4, request_no=7, purpose="continuation", message="continue")
    assert cp.begin(4, last.input_hash())
    result = ask(gateway, db, new, last)
    assert result.outcome == "completed"
    final = result.request_id
    current = reply(expert, final, last, server.text)
    with denied(PermissionError):
        cp.save(
            4,
            {},
            current,
            request_id=final,
            on_publish=lambda scope: turn.publish(
                scope, answer=server.text, request_id=rid
            ),
        )
    with denied(PermissionError):
        cp.save(
            4,
            {},
            current,
            request_id=final,
            on_publish=lambda scope: turn.publish(
                scope, answer="forged", request_id=final
            ),
        )
    assert cp.save(
        4,
        {},
        current,
        request_id=final,
        on_publish=lambda scope: turn.publish(
            scope, answer=server.text, request_id=final
        ),
    )
    msg = old.offer.message
    task = int(msg.task_id)
    with scoped(tasks, ADMIN):
        view = snapshot(tasks, 1, int(msg.root_id))
        assert view.answer == server.text and view.context.used == 8
        assert view.context.cumulative == 24 and view.context.compressions == 0
        assert (view.stats.input_tokens, view.stats.output_tokens) == (15, 9)
    rows = admin.execute(
        """SELECT request_id::text,provider_request_id,step_no,request_no,purpose,lease_epoch
                            FROM model_call WHERE task_id=%s ORDER BY request_no""",
        (task,),
    ).fetchall()
    assert [r[2:] for r in rows] == [
        (1, 5, "initial", 1),
        (3, 6, "summary", 2),
        (4, 7, "continuation", 2),
    ]
    assert Counter(r[:2] for r in rows) == Counter(
        (r["gateway"], r["provider"]) for r in server.book
    )
    assert admin.execute(
        """SELECT final_request_id FROM expert_output WHERE task_id=%s
                            AND final_request_id IS NOT NULL""",
        (task,),
    ).fetchall() == [(final,)]
    with denied(psycopg.errors.UniqueViolation):
        admin.execute(
            "INSERT INTO event(scope_id,task_id,attempt_no,kind) VALUES(1,%s,1,'task.cancelled')",
            (task,),
        )
    emit(
        "three_purposes",
        ledger=rows,
        final=final,
        claimers=2,
        winners=1,
        concurrent_calls=2,
        posts=len(server.book),
        tokens=view.context.cumulative,
        window=view.context.used,
        changed_input=False,
        stale_publish=False,
        forged_body=False,
        duplicates=0,
        missing=0,
    )


def segments(fixture, expert, gateway, server):
    admin, tasks, db = fixture
    holder, ticket = start(*fixture, ADMIN, expert)
    cp = Checkpoints(db, holder, ticket, Objects())
    task = int(ticket.offer.message.task_id)
    ids = []
    for n in (1, 2):
        p = Prompt(step_no=n, request_no=n, purpose="summary", message=f"segment {n}")
        assert cp.begin(n, p.input_hash())
        call = ask(gateway, db, ticket, p)
        assert call.outcome == "completed"
        ids.append(call.request_id)
        state = State(
            context={"request_id": str(call.request_id), "summary": server.text},
            pending=[],
            results={},
            watermark=n,
        )
        assert cp.save(n, {}, state, request_id=call.request_id)
        assert not cp.save(n, {}, state, request_id=call.request_id)
    events = admin.execute(
        """SELECT kind,request_id FROM event WHERE task_id=%s
        AND request_id IS NOT NULL ORDER BY event_id""",
        (task,),
    ).fetchall()
    assert events == [
        (kind, rid)
        for rid in ids
        for kind in ("context.compacting", "context.compacted")
    ]
    with denied(psycopg.errors.UniqueViolation):
        admin.execute(
            """INSERT INTO event(scope_id,task_id,attempt_no,lease_epoch,kind,request_id)
            VALUES(1,%s,1,2,'context.compacted',%s)""",
            (task, ids[0]),
        )
    with denied(psycopg.errors.CheckViolation):
        admin.execute(
            """INSERT INTO event(scope_id,task_id,attempt_no,lease_epoch,kind)
            VALUES(1,%s,1,2,'context.compacted')""",
            (task,),
        )
    with scoped(tasks, ADMIN):
        view = snapshot(tasks, 1, int(ticket.offer.message.root_id))
    assert view.context.cumulative == 16 and view.context.compressions == 0
    emit("two_segments", events=events, billed=16, promoted=0, replay_events=0)


def main():
    assert __debug__
    with lab() as fixture, peer() as server:
        admin, _, db = fixture
        password = uuid4().hex
        admin.execute(
            sql.SQL("CREATE ROLE aet_runner LOGIN PASSWORD {}").format(
                sql.Literal(password)
            )
        )
        for name in ("checkpoint", "runner"):
            admin.execute((ROOT / f"db/{name}_grants.sql").read_text("utf8"))
        route = Connection(
            ADMIN,
            uuid4(),
            "controlled",
            server.model,
            "controlled",
            server.base + "/v1/chat/completions",
            uuid4(),
        )
        gateway = Gateway(broker(route, server.secret))
        expert = publish(admin, ADMIN, gateway.broker, route)
        with psycopg.connect(
            db.info.dsn, user="aet_runner", password=password, autocommit=True
        ) as runner:
            services = (admin, fixture[1], runner)
            multiple(services, expert, gateway, server, db)
            segments(services, expert, gateway, server)
            crashed(services, expert, gateway, route, server, db)
        assert len(server.book) == len({r["gateway"] for r in server.book}) == 7
    emit("PASS", posts=7, completed=6, unknown=1)


if __name__ == "__main__":
    if sys.argv[1:] == ["--crash"]:
        crash_worker()
    else:
        main()
