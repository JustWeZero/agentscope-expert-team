"""Run the real AgentScope driver on loopback, with an in-process guest and object store."""

import secrets
import sys
from contextlib import contextmanager
from uuid import uuid4

import psycopg
from psycopg import sql
from pydantic import SecretStr

from baseline import ROOT, SCOPE, emit, environment
from peer import peer
from driver import drive

sys.path.extend([str(ROOT / "tests/P1-06"), str(ROOT / "tests/P1-11")])
from cluster import cluster
from lab import start

from app.catalog.presets import publish
from app.models.broker import PATHS, Broker, Connection
from app.models.gateway import Gateway
from app.models.protocol import TOOL
from app.storage import migrate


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

    drive(db, owner, ticket, gateway, tamper=tamper, expected_reads=int(not tamper))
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
         lookup=int(not tamper), calls=calls, answers=answers, ledger=ledger, posts=posts)


if __name__ == "__main__":
    assert __debug__
    environment()
    with database() as fixture, peer() as service:
        for mode in ("chat", "responses"):
            run(service, fixture, mode, True)
            run(service, fixture, mode, False)
            run(service, fixture, mode, True, tamper=True)
        emit("PASS", upstream_requests=len(service.book))
