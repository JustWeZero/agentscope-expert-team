"""PostgreSQL migration, lease fencing and receipt validation on synthetic data."""

import runpy
import time
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest

from app.catalog.presets import publish
from app.checkpoints import Checkpoints
from app.gateway import Turn
from app.gateway.candidate import verified_turn
from app.models.broker import Broker, Connection
from app.models.gateway import assistant_hash, register
from app.runner.budget import Budget
from app.scheduler import queue
from app.storage import migrate
from app.tools import digest
from contracts.tools import ReadTool
from deploy.runner import guest

TESTS = Path(__file__).resolve().parents[2]
storage = runpy.run_path(str(TESTS / "P1-12/lab.py"))
leases = runpy.run_path(str(TESTS / "P1-11/lab.py"))
ADMIN = leases["ADMIN"]
TOOL = ReadTool(name="get", description="Get code", object_id="lab", fields=("code",))
CALL = {
    "id": "call-a",
    "type": "function",
    "function": {"name": "get", "arguments": '{"object_id":"lab","field":"code"}'},
}
MESSAGE = {"role": "assistant", "content": None, "tool_calls": [CALL]}


class Objects(dict):
    def put(self, key, data):
        assert key not in self
        self[key] = data

    def get(self, key, digest, size):
        assert sha256(self[key]).hexdigest() == digest and len(self[key]) == size
        return self[key]


def run_guest(callback):
    def serve(report, dispatch):
        callback(dispatch)

    with patch.object(guest, "usage", dict), patch.object(guest, "serve", serve):
        guest.agent_session({})


def pending(turn, prompt, expert, rid):
    response = {}

    def first(dispatch):
        dispatch(
            dict(
                op="infer",
                message=prompt.message,
                name=expert.name,
                instructions=expert.instructions,
                tools=list(prompt.tools),
            )
        )
        response.update(dispatch(dict(op="complete", text="", tool_calls=[CALL])))

    run_guest(first)
    return verified_turn(
        response,
        expert,
        rid,
        prompt.message,
        [MESSAGE],
        int(turn.msg.event_id),
        turn.tools["get"].source,
    )


def seed(db):
    db.execute("""
        INSERT INTO organization DEFAULT VALUES;
        INSERT INTO principal(org_id,is_owner) VALUES (1,true),(1,false);
        INSERT INTO workspace(org_id,kind) VALUES(1,'public');
        INSERT INTO membership(org_id,workspace_id,principal_id) VALUES(1,1,1),(1,1,2);
        INSERT INTO queue_policy VALUES(1,1,true,20,20,'sandbox')
    """)
    route = Connection(ADMIN, uuid4(), "fixture", "fixed", "deterministic")
    broker = Broker("deterministic", [(route, None)])
    expert = publish(
        db, ADMIN, broker, route, context_limit=2048, tools=[(TOOL, {"code": "123"})]
    )
    return expert, broker


def prepare(db, expert, broker, *, duration=120):
    holder, ticket = leases["start"](db, db, db, ADMIN, expert, duration=duration)
    turn = Turn(db, holder, ticket, broker)
    cp = Checkpoints(db, holder, ticket, Objects())
    _, prompt = turn.read()
    budget = Budget(turn)
    assert cp.begin(1, prompt.input_hash(), on_begin=budget.charge)
    with turn.authorized():
        rid, status = register(db, turn.msg, turn.epoch, prompt, "deterministic")
        assert status == "sending"
        db.execute(
            """UPDATE model_call SET outcome='completed',finished_at=clock_timestamp(),
                    generation_id=request_id::text,first_ms=1,response_hash=%s WHERE request_id=%s""",
            (assistant_hash(MESSAGE), rid),
        )
    state = pending(turn, prompt, expert, rid)
    budget.stamp(state)
    return turn, cp, prompt, state, rid, budget


def takeover(db, turn, cp):
    pause = db.execute(
        "SELECT extract(epoch FROM due-clock_timestamp()) FROM task WHERE task_id=%s",
        (turn.key[1],),
    ).fetchone()[0]
    time.sleep(max(0, float(pause)) + 0.02)
    holder = leases["slot"](db)
    offer = queue.scan(db, holder)
    assert offer and offer.message == turn.msg
    ticket = queue.claim(db, holder, offer, timedelta(seconds=120))
    assert ticket and queue.apply(db, holder, ticket, "start")
    return Turn(db, holder, ticket, turn.broker), Checkpoints(
        db, holder, ticket, cp.store
    )


def test_upgrade_live_pending():
    with storage["cluster"](False), storage["db"]() as db, TemporaryDirectory() as tmp:
        for path in sorted(migrate.MIGRATIONS.glob("*.sql"))[:16]:
            (Path(tmp) / path.name).write_bytes(path.read_bytes())
        with patch.object(migrate, "MIGRATIONS", Path(tmp)):
            assert len(migrate.migrate(db)) == 16
        expert, broker = seed(db)
        turn, cp, _, state, rid, _ = prepare(db, expert, broker, duration=3)
        binding = turn.tools["get"]

        def legacy(scope):
            db.execute(
                """INSERT INTO tool_call(scope_id,task_id,attempt_no,call_path,step_no,
                         request_id,reply_id,call_id,source_id,source_version,input_hash)
                         VALUES(%s,%s,%s,'root',1,%s,%s,'call-a',%s,%s,%s)""",
                (
                    *turn.key,
                    rid,
                    state.reply_id,
                    binding.id,
                    binding.version,
                    digest(binding.source, CALL),
                ),
            )

        assert cp.save(1, {}, state, request_id=rid, on_publish=legacy)
        assert migrate.migrate(db) == [
            "0017_recovery.sql",
            "0018_activity.sql",
            "0019_public_signup.sql",
        ]
        assert migrate.migrate(db) == []
        assert db.execute(
            "SELECT request_id,writer_epoch FROM tool_call"
        ).fetchall() == [(rid, 1)]
        current, restored = takeover(db, turn, cp)
        assert restored.restore().state == state
        with pytest.raises(PermissionError):
            cp.restore()
        sql = "UPDATE tool_call SET started_at=clock_timestamp(),writer_epoch=%s"
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute(sql, (turn.epoch,))
        with current.authorized():
            assert db.execute(sql, (current.epoch,)).rowcount == 1
