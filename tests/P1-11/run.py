"""Isolated P1-11 acceptance. No network beyond loopback unless --key-file is supplied."""

import argparse
import asyncio
import hashlib
import json
import platform
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from unittest.mock import patch
from uuid import uuid4

import agentscope
import httpx
import psycopg
from pydantic import SecretStr, ValidationError

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from lab import ADMIN, MEMBER, lab, probe, slot, start
from peer import MODEL, provider

from app.catalog.presets import publish
from app.models.broker import ENDPOINT, Broker, Connection
from app.models.gateway import Gateway
from app.scheduler import queue
from app.storage import scoped
from contracts.models import Blocked, Prompt


def emit(case, **data):
    print(
        json.dumps(
            {"utc": datetime.now(UTC).isoformat(), "case": case, **data}, default=str
        ),
        flush=True,
    )


def summary(rows):
    def stats(field):
        a = [r[field] for r in rows]
        return [min(a), median(a), max(a)]

    emit(
        "performance",
        concurrency=1,
        n=len(rows),
        stats={
            k: stats(k) for k in ("total_ms", "first_ms", "provider_ms", "gateway_ms")
        },
    )


def audit(event, key, status, rid):
    emit(
        "http",
        stage=event,
        gateway=key,
        status=status,
        provider=rid,
        ns=time.perf_counter_ns(),
    )


def control(peer, scope):
    return Connection(
        scope, uuid4(), peer.name, MODEL, "controlled", peer.endpoint, uuid4()
    ), SecretStr(peer.secret)


async def verify(
    admin, db, broker, session, step, expected, *, timeout=30, observer=None
):
    holder, ticket = session
    frames = []
    gateway = Gateway(broker, timeout=timeout, audit=audit)

    def receive(frame):
        assert not frame.is_last
        frames.append(time.perf_counter_ns())
        if observer:
            observer()

    skip_step = expected in {
        "already_registered",
        "binding_revoked",
        "model_disabled",
        "execution_revoked",
    }
    prompt = probe(admin, session, step, begin=observer is not None or not skip_step)
    t0 = time.perf_counter_ns()
    result = await gateway.call(db, holder, ticket, prompt, receive)
    t1 = time.perf_counter_ns()
    if expected == "sensitive_response":
        assert not frames
    msg = ticket.offer.message
    row = admin.execute(
        """SELECT request_id,mode,provider_request_id,generation_id,outcome,input_tokens,output_tokens,
                        started_at,finished_at,response_hash,retry_safe FROM model_call WHERE request_id=%s""",
        (result.request_id,),
    ).fetchone()
    replay = result.outcome == "already_registered"
    sample = {
        "total_ms": result.elapsed_ms,
        "provider_ms": result.provider_ms,
        "first_ms": result.first_ms,
        "gateway_ms": result.elapsed_ms - result.provider_ms,
    }
    emit(
        "gateway",
        mode=result.mode,
        scope=msg.scope_id,
        task=msg.task_id,
        attempt=msg.attempt_no,
        epoch=ticket.offer.lease_epoch,
        binding=msg.binding_ref,
        step=prompt.step_no,
        request_no=prompt.request_no,
        call_path=prompt.call_path,
        request_id=result.request_id,
        outcome=result.outcome,
        expected=expected,
        db=row[:9] if row and not replay else None,
        terminal=result.response is not None,
        ns=[t0, *frames, t1],
        **sample,
    )
    assert result.outcome == expected, (expected, result.outcome)
    if replay:
        assert row and row[0] == result.request_id and not frames
    elif result.request_id:
        assert row[:5] == (
            result.request_id,
            broker.mode,
            result.provider_request_id,
            result.generation_id,
            expected,
        )
        blocks = result.response.content if result.response else []
        digest = None
        if len(blocks) == 1 and blocks[0].type == "text":
            digest = hashlib.sha256(blocks[0].text.encode()).digest()
        assert row[9:] == (digest, False)
    if expected == "completed":
        assert result.response.is_last and result.generation_id == result.response.id
        if result.response.usage:
            assert row[5:7] == (
                result.response.usage.input_tokens,
                result.response.usage.output_tokens,
            )
        else:
            assert row[5:7] == (None, None)
    else:
        assert result.response is None
    return result, sample


def revoke(admin, expert):
    admin.execute(
        "UPDATE model_binding SET revoked_at=clock_timestamp() WHERE binding_ref=%s",
        (expert.binding_ref,),
    )


async def live(fixture, secret):
    admin, _task, db = fixture
    route = Connection(MEMBER, uuid4(), "deepseek", MODEL, "live", ENDPOINT, uuid4())
    broker = Broker("live", [(route, secret)])
    expert = publish(admin, ADMIN, broker, route)
    session = start(*fixture, MEMBER, expert)
    with provider("A") as peer:
        entry = control(peer, MEMBER)
        synthetic = Broker("controlled", [entry])
        other = publish(admin, ADMIN, synthetic, entry[0])
        second = start(*fixture, MEMBER, other)
        await verify(admin, db, broker, second, 1, "mode_mismatch")
        await verify(admin, db, synthetic, session, 1, "mode_mismatch")
        assert not peer.book
        rows = []
        ids = set()
        for i in range(1, 6):
            result, sample = await verify(admin, db, broker, session, i, "completed")
            assert result.generation_id and result.generation_id not in ids
            ids.add(result.generation_id)
            assert result.response.usage and result.response.content[0].text.strip()
            rows.append(sample)
        summary(rows)
        await verify(admin, db, broker, session, 1, "already_registered")
        await verify(admin, db, Broker("live", []), session, 6, "configuration_missing")
        admin.execute("UPDATE membership SET enabled=false WHERE scope_id=2")
        await verify(admin, db, broker, session, 6, "execution_revoked")
        admin.execute("UPDATE membership SET enabled=true WHERE scope_id=2")
        # A separate, fixed release lets us test both permanent revocations.
        disabled = publish(admin, ADMIN, broker, route)
        blocked = start(*fixture, MEMBER, disabled)
        admin.execute(
            """UPDATE resource_version SET revoked_at=clock_timestamp()
               WHERE resource_id=%s AND version=%s""",
            (disabled.model_id, disabled.model_version),
        )
        await verify(admin, db, broker, blocked, 1, "model_disabled")
        revoke(admin, expert)
        for i in range(6, 11):
            await verify(admin, db, broker, session, i, "binding_revoked")
        assert not peer.book
        assert admin.execute(
            "SELECT count(*) FROM model_call WHERE mode='live'"
        ).fetchone() == (5,)
        emit(
            "disabled",
            registered=5,
            peer_calls=len(peer.book),
            source="deepseek",
            model=MODEL,
        )


def forbidden(action, error):
    try:
        action()
    except error:
        return
    raise AssertionError("accepted forbidden action")


async def takeover(fixture, preset, broker, peer):
    admin, _task, db = fixture
    before = len(peer.book)
    session = start(*fixture, MEMBER, preset, duration=0.8)
    original, _ = await verify(admin, db, broker, session, 1, "completed")
    await asyncio.sleep(0.85)

    def claim():
        holder = slot(admin)
        offer = queue.scan(db, holder)
        assert offer and offer.message.task_id == session[1].offer.message.task_id
        ticket = queue.claim(db, holder, offer, timedelta(seconds=60))
        assert ticket and queue.apply(db, holder, ticket, "start")
        return holder, ticket

    replacement = claim()
    await verify(admin, db, broker, session, 2, "execution_revoked")
    replay, _ = await verify(admin, db, broker, replacement, 1, "already_registered")
    assert replay.request_id == original.request_id
    task = int(session[1].offer.message.task_id)
    with admin.transaction():
        admin.execute(
            "UPDATE task SET state='failed',holder=NULL,due=NULL,claimed_at=NULL WHERE task_id=%s",
            (task,),
        )
        admin.execute(
            "INSERT INTO attempt(scope_id,task_id,attempt_no) VALUES(2,%s,2)", (task,)
        )
        admin.execute(
            "UPDATE task SET state='ready',attempt_no=2 WHERE task_id=%s", (task,)
        )
        event = admin.execute(
            "INSERT INTO event(scope_id,task_id,attempt_no,kind) VALUES(2,%s,2,'task.submitted') RETURNING event_id",
            (task,),
        ).fetchone()[0]
        admin.execute(
            "INSERT INTO outbox(scope_id,task_id,attempt_no,action,action_version,event_id) VALUES(2,%s,2,'dispatch','v1:1:0',%s)",
            (task, event),
        )
    retry = claim()
    replay, _ = await verify(admin, db, broker, retry, 1, "already_registered")
    assert replay.request_id == original.request_id
    await verify(admin, db, broker, replacement, 2, "execution_revoked")
    assert len(peer.book) == before + 1
    emit("takeover", task=task, requests=1, attempts=2, leases=3)


async def credential_retry(admin, db, broker, session, peer):
    gateway = Gateway(broker, audit=audit)
    before = len(peer.book)
    authorize = broker.authorize
    first = probe(admin, session, 82)
    late = probe(admin, session, 85)

    def unavailable(route):
        # Fail only after a committed reservation, or after the peer has seen the POST.
        if (
            len(peer.book) > before
            or admin.execute(
                "SELECT 1 FROM model_call WHERE call_path=%s AND outcome='sending'",
                (first.call_path,),
            ).fetchone()
        ):
            raise Blocked("credential_unavailable")
        return authorize(route)

    async def call(prompt):
        return await gateway.call(db, *session, prompt, lambda _: None)

    with patch.object(broker, "authorize", unavailable):
        early = await call(first)
    assert early.outcome == "credential_unavailable" and early.retry_safe
    repeat = await call(first)
    assert (
        repeat.outcome == "already_registered" and repeat.request_id == early.request_id
    )
    assert len(peer.book) == before
    retry = first.model_copy(update={"request_no": 83, "retry_of": early.request_id})
    success = await call(retry)
    assert success.outcome == "completed" and success.request_id != early.request_id
    assert (
        await call(retry.model_copy(update={"request_no": 84}))
    ).outcome == "ledger_conflict"
    assert len(peer.book) == before + 1
    before = len(peer.book)
    with patch.object(broker, "authorize", unavailable):
        sent = await call(late)
    assert sent.outcome == "credential_unavailable" and not sent.retry_safe
    unsafe = late.model_copy(update={"request_no": 86, "retry_of": sent.request_id})
    assert (await call(unsafe)).outcome == "ledger_conflict"
    assert len(peer.book) == before + 1
    rows = admin.execute(
        """SELECT request_id,retry_of,retry_safe FROM model_call
           WHERE call_path IN (%s,%s) ORDER BY request_no""",
        (first.call_path, late.call_path),
    ).fetchall()
    assert rows == [
        (early.request_id, None, True),
        (success.request_id, early.request_id, False),
        (sent.request_id, None, False),
    ]
    emit(
        "credential_retry", ledger=rows, pre_post=0, explicit_posts=1, unsafe_reposts=0
    )
    return early.request_id


async def controlled(fixture):
    admin, task, db = fixture
    with provider("A") as a, provider("B") as b:
        route, key = control(a, MEMBER)
        second, key2 = control(b, ADMIN)
        broker = Broker("controlled", [(route, key), (second, key2)])
        forbidden(lambda: publish(admin, MEMBER, broker, route), PermissionError)
        forbidden(
            lambda: Prompt(
                step_no=1, request_no=1, purpose="initial", message="x", model=MODEL
            ),
            ValidationError,
        )
        forbidden(
            lambda: task.execute("SELECT * FROM model_call"),
            psycopg.errors.InsufficientPrivilege,
        )
        forbidden(
            lambda: db.execute("DELETE FROM model_binding"),
            psycopg.errors.InsufficientPrivilege,
        )
        expert = publish(admin, ADMIN, broker, route)
        other = publish(admin, ADMIN, broker, second, name="other")
        session = start(*fixture, MEMBER, expert)
        other_session = start(*fixture, ADMIN, other)
        with scoped(db, MEMBER):
            assert db.execute("SELECT count(*) FROM model_binding").fetchone() == (1,)
        forbidden(
            lambda: admin.execute(
                "UPDATE model_binding SET model_version=model_version+1"
            ),
            psycopg.errors.CheckViolation,
        )
        emit(
            "authorization",
            denied=[
                "publish",
                "override",
                "task_ledger",
                "scheduler_delete",
                "rls",
                "rebind",
            ],
        )
        await verify(
            admin, db, broker, (other_session[0], session[1]), 1, "execution_revoked"
        )
        await verify(
            admin, db, Broker("controlled", []), session, 1, "configuration_missing"
        )
        await verify(
            admin,
            db,
            Broker("controlled", [(route, key2)]),
            session,
            1,
            "configuration_changed",
        )
        await verify(
            admin,
            db,
            Broker("controlled", [(replace(route, endpoint=b.endpoint), key)]),
            session,
            1,
            "configuration_changed",
        )
        assert not a.book and not b.book
        r, _ = await verify(admin, db, broker, other_session, 1, "completed")
        assert r.response.content[0].text == "B." and len(b.book) == 1 and not a.book
        preset = publish(admin, ADMIN, broker, route)
        assert (
            preset.version == expert.version + 1
            and preset.binding_ref != expert.binding_ref
        )
        rows = []
        for step in range(1, 6):
            r, sample = await verify(admin, db, broker, session, step, "completed")
            assert r.response.content[0].text == "A."
            assert (a.book[-1]["provider"], a.book[-1]["generation"]) == (
                r.provider_request_id,
                r.generation_id,
            )
            assert (r.response.usage.input_tokens, r.response.usage.output_tokens) == (
                4,
                2,
            )
            rows.append(sample)
        summary(rows)
        await verify(admin, db, broker, session, 1, "already_registered")
        assert len(a.book) == 5 and len(b.book) == 1
        cases = {
            "drop": "missing_terminal",
            "mixed": "mixed_generation",
            "length": "length",
            "filtered": "filtered",
            "tools": "completed",
            "partial_tool": "invalid_stream",
            "wrong_tool": "invalid_tool",
            "missing_finish": "missing_finish",
            "missing_done": "missing_terminal",
            "unknown_usage": "completed",
            "unauthorized": "authentication",
            "unavailable": "upstream_unknown",
            "limit": "rate_limited",
            "redirect": "upstream_rejected",
            "reflect": "invalid_identifier",
            "prefix": "completed",
            "split_secret": "sensitive_response",
            "delay": "timeout",
        }
        for step, (scenario, expected) in enumerate(cases.items(), 6):
            a.scenario = scenario
            before = len(a.book)
            emit("inject", scenario=scenario, step=step)
            result, _ = await verify(
                admin,
                db,
                broker,
                session,
                step,
                expected,
                timeout=0.3 if scenario == "delay" else 4,
            )
            if scenario == "prefix":
                assert (
                    result.first_ms and result.response.content[0].text == a.secret[0]
                )
            if scenario == "unknown_usage":
                assert result.response.usage is None
            if scenario == "tools":
                tool = result.response.content[0]
                assert (tool.id, tool.name, tool.input) == ("call01", "lookup", "{}")
            await verify(admin, db, broker, session, step, "already_registered")
            assert len(a.book) == before + 1 and len(b.book) == 1

        started = asyncio.Event()
        current = asyncio.create_task(
            Gateway(broker, audit=audit).call(
                db,
                *session,
                probe(admin, session, 70),
                lambda _: started.set(),
            )
        )
        await asyncio.wait_for(started.wait(), 4)
        await verify(admin, db, broker, session, 70, "already_registered")
        current.cancel()
        try:
            await current
            raise AssertionError("cancel swallowed")
        except asyncio.CancelledError:
            pass
        assert admin.execute(
            "SELECT outcome FROM model_call WHERE request_no=70"
        ).fetchone() == ("cancelled",)
        await verify(admin, db, broker, session, 70, "already_registered")
        emit("cancel", step=70, outcome="cancelled")

        a.scenario = "ok"

        def fake_completion():
            raise Blocked("completed")

        await verify(
            admin, db, broker, session, 80, "callback_failed", observer=fake_completion
        )
        await verify(
            admin,
            db,
            broker,
            session,
            81,
            "timeout",
            observer=lambda: time.sleep(0.3),
            timeout=0.2,
        )
        skipped = await credential_retry(admin, db, broker, session, a)
        await takeover(fixture, preset, broker, a)
        fake = Connection(MEMBER, uuid4(), "fixture", MODEL, "deterministic")
        deterministic = Broker("deterministic", [(fake, None)])
        deterministic_expert = publish(admin, ADMIN, deterministic, fake)
        fixture_session = start(*fixture, MEMBER, deterministic_expert)
        count = len(a.book)
        await verify(admin, db, deterministic, fixture_session, 1, "completed")
        await verify(admin, db, deterministic, session, 71, "mode_mismatch")
        await verify(admin, db, broker, fixture_session, 1, "mode_mismatch")
        admin.execute("UPDATE membership SET enabled=false WHERE scope_id=2")
        await verify(admin, db, broker, session, 72, "execution_revoked")
        admin.execute("UPDATE membership SET enabled=true WHERE scope_id=2")
        assert len(a.book) == count
        await verify(
            admin,
            db,
            broker,
            session,
            73,
            "binding_revoked",
            observer=lambda: revoke(admin, expert),
        )
        assert len(a.book) == count + 1
        before = len(a.book)
        for step in range(74, 79):
            await verify(admin, db, broker, session, step, "binding_revoked")
        admin.execute(
            "UPDATE resource_version SET revoked_at=clock_timestamp() WHERE resource_id=%s AND version=%s",
            (other.model_id, other.model_version),
        )
        await verify(admin, db, broker, other_session, 2, "model_disabled")
        assert len(a.book) == before and len(b.book) == 1
        forbidden(
            lambda: admin.execute(
                "INSERT INTO step VALUES(2,%s,1,'root',1,sha256('x'))",
                (int(session[1].offer.message.task_id),),
            ),
            psycopg.errors.CheckViolation,
        )
        emit("step_after_revocation", sqlstate="23514")
        calls = admin.execute(
            "SELECT request_id::text FROM model_call WHERE mode='controlled'"
        ).fetchall()
        assert sorted(k for (k,) in calls) == sorted(
            [str(skipped), *(item["gateway"] for item in a.book + b.book)]
        )
        assert all(item["authorized"] for item in a.book + b.book)
        emit("peer", A=a.book, B=b.book, disabled_calls=0, duplicate_calls=0)


def main():
    assert __debug__ and agentscope.__version__ == "2.0.13"
    parser = argparse.ArgumentParser()
    parser.add_argument("--key-file", type=Path)
    args = parser.parse_args()
    files = [
        *ROOT.glob("app/**/*.py"),
        *ROOT.glob("contracts/**/*.py"),
        *ROOT.glob("db/**/*.sql"),
        *HERE.glob("*.py"),
        ROOT / "uv.lock",
        ROOT / "tests/P1-04/cluster.py",
    ]
    with lab() as fixture:
        mode = "live" if args.key_file else "controlled"
        emit(
            "environment",
            mode=mode,
            python=platform.python_version(),
            host=platform.platform(),
            httpx=httpx.__version__,
            postgres=fixture[0].execute("SHOW server_version").fetchone()[0],
            agentscope=agentscope.__version__,
            migration="rollback 6; upgraded 7 through 13; replay []",
            source={
                p.relative_to(ROOT).as_posix(): hashlib.sha256(
                    p.read_text("utf8").encode()
                ).hexdigest()
                for p in sorted(files)
            },
        )
        if args.key_file:
            asyncio.run(
                live(fixture, SecretStr(args.key_file.read_text("utf-8-sig").strip()))
            )
        else:
            asyncio.run(controlled(fixture))
    emit("PASS", mode=mode, shutdown=True)


if __name__ == "__main__":
    main()
