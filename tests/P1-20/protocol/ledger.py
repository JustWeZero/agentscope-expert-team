"""Run the real AgentScope driver on loopback, with an in-process guest and object store."""

import asyncio
import os
import secrets
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from pydantic import SecretStr

from baseline import ROOT, SCOPE, emit, environment
from peer import peer

sys.path.extend([str(ROOT / "tests/P1-06"), str(ROOT / "tests/P1-11")])
from cluster import cluster
from lab import start

from app import runner, tools
from app.catalog.presets import publish
from app.models.broker import PATHS, Broker, Connection
from app.models.gateway import Gateway
from app.models.protocol import TOOL
from app.scheduler import queue
from app.storage import migrate
from deploy.runner import guest


class Objects(dict):
    bucket = "memory"

    def __init__(self):
        self.client = self

    def head_bucket(self, **kw):
        assert kw["Bucket"] == self.bucket

    def put(self, key, body):
        assert key not in self
        self[key] = body

    def get(self, key, digest, size):
        data = self[key]
        assert len(data) == size and sha256(data).hexdigest() == digest
        return data


@contextmanager
def database():
    with cluster() as dsn, psycopg.connect(dsn, autocommit=True) as admin:
        versions = migrate.migrate(admin)
        admin.execute("""
            INSERT INTO organization DEFAULT VALUES;
            INSERT INTO principal(org_id,is_owner) VALUES (1,true);
            INSERT INTO workspace(org_id,kind,personal_owner) VALUES(1,'personal',1);
            INSERT INTO membership(org_id,workspace_id,principal_id) VALUES(1,1,1);
            INSERT INTO queue_policy VALUES(1,1,true,20,20,'sandbox');
            CREATE ROLE aet_scheduler;
        """)

        def role(name, *grants):
            password = secrets.token_hex(24)
            admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(name), sql.Literal(password)
            ))
            for grant in grants:
                admin.execute((ROOT / "db" / f"{grant}_grants.sql").read_text("utf8"))
            return psycopg.connect(dsn, user=name, password=password, autocommit=True)

        with (
            role("aet_tasks", "task") as tasks,
            role("aet_runner", "scheduler", "checkpoint", "model", "runner") as db,
        ):
            emit("database", migration=versions[-1], postgres=admin.info.server_version,
                 tasks=tasks.info.user, runner=db.info.user)
            yield admin, tasks, db


def run(s, fixture, protocol, stream, tamper=False):
    admin, _, db = fixture
    number = str(secrets.randbelow(90_000_000) + 10_000_000)
    route = Connection(
        SCOPE, uuid4(), "fixture", s.model, "controlled", s.base + PATHS[protocol],
        uuid4(), stream, False, protocol,
    )
    broker = Broker("controlled", [(route, SecretStr(s.secret))])
    gateway = Gateway(broker)
    expert = publish(admin, SCOPE, broker, route, tools=[(TOOL, {"short": number})], context_limit=8192)
    owner, ticket = start(*fixture, SCOPE, expert)
    task = int(ticket.offer.message.task_id)
    before = len(s.book)

    class Pool:
        holder = owner
        hello = {"interval": 10}

        def call(self, action, **args):
            if action == "open":
                return 1, None
            if action == "release":
                return
            if action == "renew":
                assert queue.apply(db, owner, ticket, "renew")
                return
            args.pop("handle")
            value = executor.submit(dispatch, {"op": action, **args}).result()
            if tamper and action == "complete":
                value["event"]["tool_calls"][0]["input"] = '{"object_id":"other","field":"short"}'
            return value

    def serve(report, delegate):
        nonlocal dispatch
        dispatch = delegate
        assert report["agentscope"] == "2.0.13"
        state = asyncio.run(runner.execute(Pool(), db, gateway, Objects(), ticket))
        assert state == ("invalid_candidate" if tamper else "done"), state

    dispatch = None
    with (
        ThreadPoolExecutor(1) as executor,
        patch.object(guest, "usage", dict),
        patch.object(guest, "serve", serve),
        patch.dict(os.environ, OPENBLAS_NUM_THREADS="1"),
        patch.object(tools, "lookup", wraps=tools.lookup) as reads,
    ):
        guest.agent_session({})
        assert reads.call_count == int(not tamper)
    posts = s.book[before:]
    ledger = admin.execute("""
        SELECT request_id::text,provider_request_id,generation_id,purpose,outcome,first_ms,
               input_tokens,output_tokens FROM model_call WHERE task_id=%s ORDER BY request_no
    """, (task,)).fetchall()
    assert len(posts) == len(ledger) == (1 if tamper else 2)
    assert [(p["client"], p["provider"], p["generation"]) for p in posts] == [r[:3] for r in ledger]
    assert all(row[4] == "completed" and row[5] > 0 for row in ledger)
    calls = admin.execute("""
        SELECT request_id::text,call_id,consumed_by::text FROM tool_call WHERE task_id=%s
    """, (task,)).fetchall()
    answers = admin.execute("""
        SELECT body FROM expert_output o JOIN event e USING(scope_id,task_id,attempt_no,event_id)
        WHERE o.task_id=%s AND e.kind='task.done'
    """, (task,)).fetchall()
    if tamper:
        assert not calls and not answers
    else:
        assert calls == [(ledger[0][0], "call_" + ledger[0][1], ledger[1][0])]
        assert answers == [(number,)]
        assert [r[3] for r in ledger] == ["initial", "continuation"]
    emit("driver", task=task, protocol=protocol, stream=stream, tamper=tamper,
         lookup=reads.call_count, calls=calls, answers=answers, ledger=ledger, posts=posts)


if __name__ == "__main__":
    assert __debug__
    environment()
    with database() as fixture, peer() as service:
        for mode in ("chat", "responses"):
            run(service, fixture, mode, True)
            run(service, fixture, mode, False)
            run(service, fixture, mode, True, tamper=True)
        emit("PASS", upstream_requests=len(service.book))
