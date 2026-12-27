"""One isolated source tree, PostgreSQL cluster and loopback provider per side."""

import asyncio
import json
import secrets
import sys
from contextlib import nullcontext
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from subprocess import run as run_process
from time import perf_counter_ns
from unittest.mock import patch
from uuid import uuid4

import psycopg
from agentscope.message import AssistantMsg, UserMsg
from agentscope.state import AgentState
from psycopg import sql
from pydantic import SecretStr

TESTS = Path(__file__).resolve().parents[1]
ROOT = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(ROOT), str(TESTS / "P1-04"), str(TESTS / "P1-13/compat")]
from cluster import cluster
from peer import peer

from app.catalog.presets import publish
from app.gateway import Turn
from app.models.broker import Broker, Connection
from app.models.gateway import Gateway
from app.runner import execute
from app.scheduler import queue
from app.storage import Scope, migrate, scoped
from app.tasks.commands import submit
from app.tasks.queries import snapshot
from contracts.tasks import Submit

SCOPE = Scope(1, 1, 1, 1)
FIRST = "我的项目号是 862431。请记住。" + "x" * 1320
FOLLOW = "刚才我的项目编号是什么？请只回答编号。"
REPLIES = ("已记住。", "项目号是 862431。", "862431")


class Guest:
    """Supply the two guest replies locally. The scheduler still checks renewals."""

    def __init__(self, db, ticket):
        self.hello = {"interval": 10}
        self.db, self.ticket, self.holder = db, ticket, ticket.holder

    def call(self, action, **args):
        if action == "open":
            return 1, None
        if action == "infer":
            self.user = UserMsg(name="user", content=args["message"])
            self.name = args["name"]
            return {"kind": "model", "message": args["message"]}
        if action == "complete":
            answer = AssistantMsg(name=self.name, content=args["text"])
            state = AgentState(context=[self.user, answer])
            state.reply_id = answer.id
            return {
                "kind": "candidate",
                "text": args["text"],
                "reply_id": answer.id,
                "agent_state": state.model_dump(mode="json"),
            }
        if action == "renew":
            assert queue.apply(self.db, self.holder, self.ticket, "renew")
        else:
            assert action == "release"


class Objects(dict):
    bucket = "memory"

    def __init__(self):
        self.client = self

    def head_bucket(self, **kwargs):
        assert kwargs["Bucket"] == self.bucket

    def put(self, key, body):
        assert key not in self
        self[key] = body

    def get(self, key, digest, size):
        data = self[key]
        assert len(data) == size and sha256(data).hexdigest() == digest
        return data


def role(admin, config, name, *grants):
    password = secrets.token_hex(24)
    admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(name), sql.Literal(password)
        )
    )
    for grant in grants:
        admin.execute((ROOT / f"db/{grant}_grants.sql").read_text("utf8"))
    return psycopg.connect(
        **dict(config, user=name, password=password), autocommit=True
    )


class TimedGateway(Gateway):
    def __init__(self, broker, server):
        self.server, self.audit_log, self.registrations = server, [], []
        self.waits, self.register_waits = [], []
        self.elapsed = []
        self.messages = sha256()
        super().__init__(broker, audit=lambda *args: self.audit_log.append(args))

    async def call(self, *args, **kwargs):
        self.wait_start = len(self.waits)
        result = await super().call(*args, **kwargs)
        self.elapsed.append(result.elapsed_ms)
        return result

    async def _request(self, route, expert, prompt, result, delta, elapsed, *rest):
        # Gateway.call's clock starts before authorization. Its transaction has
        # committed and the HTTP client has not been constructed at this point.
        self.registrations.append((str(result.request_id), round(elapsed(), 4)))
        self.register_waits.append(self.waits[self.wait_start :])
        self.server.parts = (REPLIES[len(self.server.book)],)
        response = await super()._request(
            route, expert, prompt, result, delta, elapsed, *rest
        )
        self.messages.update(
            json.dumps(self.server.last_messages, sort_keys=True).encode()
        )
        return response


def sample(admin, tasks, runner, holder, expert, broker, server, candidate, profile):
    server.book.clear()
    gateway, store = TimedGateway(broker, server), Objects()

    def run(message, conversation=None):
        body = Submit(
            command="submit",
            resource_id=str(expert.resource_id),
            version=expert.version,
            conversation_id=conversation,
            message=message,
        )
        with scoped(tasks, SCOPE):
            receipt = submit(tasks, 1, body, uuid4().hex, True)
        offer = queue.scan(runner, holder)
        assert offer and offer.message.root_id == receipt.root_id
        ticket = queue.claim(runner, holder, offer, timedelta(seconds=90))
        assert ticket and queue.apply(runner, holder, ticket, "start")
        result = asyncio.run(
            execute(Guest(runner, ticket), runner, gateway, store, ticket)
        )
        assert result == "done", result
        return receipt

    first = run(FIRST)
    assert len(server.book) == 1
    # 0012 commits context.compacting separately before Gateway.call. 0013
    # writes it in the reservation transaction. Keep both timing boundaries.
    event_times = []
    if not candidate:
        original = Turn.context_event

        def event(turn, kind):
            start = perf_counter_ns()
            original(turn, kind)
            if kind == "context.compacting":
                event_times.append((perf_counter_ns() - start) / 1e6)

        capture = patch.object(Turn, "context_event", event)
    waits = gateway.waits
    wait = psycopg.Connection.wait

    def timed_wait(*args, **kwargs):
        start = perf_counter_ns()
        value = wait(*args, **kwargs)
        waits.append(perf_counter_ns() - start)
        return value

    probe = patch.object(psycopg.Connection, "wait", timed_wait)
    with probe if profile else nullcontext(), nullcontext() if candidate else capture:
        start = perf_counter_ns()
        follow = run(FOLLOW, first.conversation_id)
        with scoped(tasks, SCOPE):
            before = perf_counter_ns()
            n = len(waits)
            view = snapshot(tasks, 1, int(follow.root_id))
            after = perf_counter_ns()
            m = len(waits)
        end = perf_counter_ns()

    assert view.state == "done" and view.answer == REPLIES[2]
    assert len(view.history) == 1 and view.history[0].message == FIRST
    assert view.history[0].answer == REPLIES[0]
    assert REPLIES[1] in server.last_messages[1]["content"]
    assert server.last_messages[-1]["content"] == FOLLOW
    assert view.context.compressions == 1 and not view.context.partial
    assert view.context.used == 8 and view.context.cumulative == 24
    stats = [view.stats.input_tokens, view.stats.output_tokens]
    assert stats == ([10, 6] if candidate else [5, 3])

    rows = admin.execute(
        """SELECT m.request_id::text,m.provider_request_id,m.generation_id,m.outcome,
                  m.input_tokens,m.output_tokens,m.step_no,to_jsonb(m)->>'purpose',
                  (to_jsonb(m)->>'request_no')::int,t.root_id
           FROM model_call m JOIN task t USING(scope_id,task_id)
           JOIN root_task r USING(scope_id,root_id)
           WHERE r.conversation_id=%s ORDER BY m.started_at""",
        (int(first.conversation_id),),
    ).fetchall()
    assert len(rows) == len(gateway.registrations) == len(server.book) == 3
    assert len({r[0] for r in rows}) == len({r[1] for r in rows}) == 3
    assert [r[-1] for r in rows] == [
        int(first.root_id),
        int(follow.root_id),
        int(follow.root_id),
    ]
    calls = []
    for i, (row, post, registration) in enumerate(
        zip(rows, server.book, gateway.registrations)
    ):
        rid, provider = row[:2]
        assert post["authorized"] and post["path"] == "/v1/chat/completions"
        assert (
            post["gateway"] == rid == registration[0] and post["provider"] == provider
        )
        assert row[2:6] == ("chatcmpl-" + provider, "completed", 5, 3)
        purpose = ("initial", "summary", "initial")[i]
        if candidate:
            assert row[7] == purpose and row[8] == (1, 1, 2)[i]
        assert gateway.audit_log[i * 2 : i * 2 + 2] == [
            ("post", rid, None, None),
            ("response", rid, 200, provider),
        ]
        calls.append(
            {
                "gateway": rid,
                "provider": provider,
                "purpose": purpose,
                "step": row[6],
                "request_no": row[8],
                "tokens": row[4:6],
                "status": 200,
            }
        )
    assert len(gateway.audit_log) == 6
    (ref,) = admin.execute(
        """SELECT to_jsonb(o)->>'final_request_id',o.body,r.object_key
           FROM event e JOIN expert_output o USING(scope_id,task_id,attempt_no,event_id)
           JOIN current_checkpoint c USING(scope_id,task_id,attempt_no,lease_epoch)
           JOIN object_ref r ON (r.scope_id,r.task_id,r.attempt_no,r.call_path,r.step_no)=
                (c.scope_id,c.task_id,c.attempt_no,c.call_path,c.step_no)
           WHERE e.kind='task.done' AND e.task_id=%s AND r.logical_name='state'""",
        (int(view.task.task_id),),
    ).fetchall()
    assert ref[0] == (rows[2][0] if candidate else None) and ref[1] == view.answer
    checkpoint = json.loads(store[ref[2]])["context"]["request_id"]
    assert checkpoint == rows[2][0]
    if candidate:
        assert admin.execute(
            "SELECT request_id::text,body FROM context_summary WHERE root_id=%s",
            (int(follow.root_id),),
        ).fetchall() == [(rows[1][0], REPLIES[1])]
        with scoped(tasks, SCOPE):
            assert tasks.execute(
                "SELECT request_id::text FROM context_calls WHERE root_id=%s AND answer",
                (int(follow.root_id),),
            ).fetchall() == [(rows[2][0],)]
    assert len(event_times) == int(not candidate)
    assert admin.execute(
        "SELECT count(*) FROM event WHERE task_id=%s AND kind='context.compacting'",
        (int(view.task.task_id),),
    ).fetchone() == (1,)
    elapsed = {
        "first_request": gateway.elapsed[0],
        "summary_request": gateway.elapsed[1],
        "answer_request": gateway.elapsed[2],
        "summary": gateway.registrations[1][1],
        "summary_with_event": gateway.registrations[1][1] + sum(event_times),
        "initial": gateway.registrations[2][1],
        "snapshot": (after - before) / 1e6,
        "follow": (end - start) / 1e6,
    }
    assert (
        0
        < elapsed["summary"] + elapsed["initial"] + elapsed["snapshot"]
        < elapsed["follow"]
    )
    result = {
        "ms": elapsed,
        "calls": calls,
        "checkpoint": checkpoint,
        "final_request_id": ref[0],
        "messages_sha256": gateway.messages.hexdigest(),
        "used": view.context.used,
        "cumulative": view.context.cumulative,
        "turn": stats,
        "posts": len(server.book),
        "rows": len(rows),
        "errors": 0,
    }
    # Keep planning observations outside the timed region and out of the statement cache.
    for db, label, fragment in (
        (tasks, "context_plans", "FROM context_calls WHERE"),
        (runner, "registration_plans", "INSERT INTO model_call"),
    ):
        result[label] = db.execute(
            """SELECT custom_plans, generic_plans FROM pg_prepared_statements
               WHERE strpos(statement,%s)>0""",
            (fragment,),
            prepare=False,
        ).fetchone()
    if profile:
        summary, initial = gateway.register_waits[1:]
        result["psycopg_wait"] = {
            "calls": len(waits),
            "ms": sum(waits) / 1e6,
            "snapshot_calls": m - n,
            "snapshot_ms": sum(waits[n:m]) / 1e6,
            "summary_calls": len(summary),
            "summary_ms": sum(summary) / 1e6,
            "initial_calls": len(initial),
            "initial_ms": sum(initial) / 1e6,
        }
    return result


def pg_process(command, *, check, **options):
    # On Windows pg_ctl exclusively locks its log. Keep it beside each new PGDATA.
    if "-l" in command:
        data = command[command.index("-D") + 1]
        command[command.index("-l") + 1] = data.parent / "server.log"
    return run_process(command, check=check, **options)


def main():
    assert __debug__ and migrate.MIGRATIONS == ROOT / "db/migrations"
    with (
        patch("cluster.subprocess.run", pg_process),
        cluster() as config,
        psycopg.connect(**config, autocommit=True) as admin,
        peer() as server,
    ):
        versions = migrate.migrate(admin)
        candidate = len(versions) > 12
        assert len(versions) in ((12, 13) if sys.argv[2] == "before" else (13, 14, 15))
        admin.execute("""
          INSERT INTO organization DEFAULT VALUES;
          INSERT INTO principal(org_id,is_owner) VALUES (1,true);
          INSERT INTO workspace(org_id,kind) VALUES (1,'public');
          INSERT INTO membership(org_id,workspace_id,principal_id) VALUES(1,1,1);
          INSERT INTO queue_policy VALUES(1,1,true,20,1,'sandbox');
          CREATE ROLE aet_scheduler
        """)
        holder = uuid4()
        admin.execute(
            """INSERT INTO executor VALUES(%s,sha256(%s),1,'direct','sandbox',
               clock_timestamp()+interval '10 minutes',gen_random_uuid(),gen_random_uuid(),true)""",
            (holder, secrets.token_bytes(32)),
        )
        server.capture_turn = True
        route = Connection(
            SCOPE,
            uuid4(),
            "controlled",
            server.model,
            "controlled",
            server.base + "/v1/chat/completions",
            uuid4(),
        )
        broker = Broker("controlled", [(route, SecretStr(server.secret))])
        expert = publish(admin, SCOPE, broker, route, context_limit=2048)
        with (
            role(admin, config, "aet_tasks", "task") as tasks,
            role(
                admin,
                config,
                "aet_runner",
                "scheduler",
                "checkpoint",
                "model",
                "runner",
            ) as runner,
        ):
            # P1-14 fails on prior_turns when the prepared statement goes generic.
            # Match the candidate grant without changing either query or connection.
            if not candidate:
                admin.execute("GRANT SELECT ON preset_release TO aet_runner")
            settings = admin.execute(
                """SELECT current_setting('server_version'),current_setting('fsync'),
                   current_setting('synchronous_commit'),current_setting('transaction_isolation')"""
            ).fetchone()
            print(
                json.dumps(
                    {
                        "migration": versions[-1],
                        "postgres": settings,
                        "prepare_threshold": runner.prepare_threshold,
                        "fixture_grant_preset_release": not candidate,
                    }
                ),
                flush=True,
            )
            for phase in sys.stdin:
                try:
                    result = sample(
                        admin,
                        tasks,
                        runner,
                        holder,
                        expert,
                        broker,
                        server,
                        candidate,
                        phase.strip() == "profile",
                    )
                except Exception as error:
                    print(
                        json.dumps(
                            {
                                "error": type(error).__name__,
                                "errors": 1,
                                "posts": len(server.book),
                                "sqlstate": getattr(error, "sqlstate", None),
                            }
                        ),
                        flush=True,
                    )
                    raise
                print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
