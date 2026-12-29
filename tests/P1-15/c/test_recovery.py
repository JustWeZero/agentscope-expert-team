"""PostgreSQL migration, lease fencing and receipt validation on synthetic data."""

import json
import runpy
import subprocess
import time
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest

from app import operations, tools
from app.catalog.presets import publish
from app.checkpoints import Blocked, Checkpoints, State
from app.gateway import Turn
from app.gateway.candidate import verified_turn, verify_feedback
from app.models.broker import Broker, Connection
from app.models.gateway import assistant_hash, register
from app.runner.budget import Budget
from app.runner.recovery import UnknownOperation, restore
from app.runner.tools import invoke, seal
from app.scheduler import queue
from app.storage import migrate
from app.tools import digest
from contracts.models import Blocked as ModelBlocked
from contracts.tools import ReadTool
from deploy.runner import guest
from tests.migration_checks import migration_names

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


def prepare(db, expert, broker, *, duration=120, legacy=False):
    holder, ticket = leases["start"](db, db, db, ADMIN, expert, duration=duration)
    turn = Turn(db, holder, ticket, broker)
    cp = Checkpoints(db, holder, ticket, Objects())
    _, prompt = turn.read()
    budget = Budget(turn)
    def charge_legacy(scope):
        db.execute(
            "INSERT INTO execution_budget(scope_id,task_id,max_steps,active_ms) VALUES (%s,%s,1,1000)",
            turn.key[:2],
        )

    assert cp.begin(1, prompt.input_hash(), on_begin=charge_legacy if legacy else budget.charge)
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
    if legacy:
        state.remaining = state.remaining_ms = 0
    return turn, cp, prompt, state, rid, budget


def takeover(db, turn, cp):
    timeout = time.monotonic() + 30
    while True:
        pause = db.execute(
            "SELECT extract(epoch FROM due-clock_timestamp()) FROM task WHERE task_id=%s",
            (turn.key[1],),
        ).fetchone()[0]
        if pause <= 0:
            break
        assert time.monotonic() < timeout, "lease did not expire"
        time.sleep(min(float(pause) + 0.02, 1))
    holder = leases["slot"](db)
    offer = queue.scan(db, holder)
    assert offer and offer.message == turn.msg
    ticket = queue.claim(db, holder, offer, timedelta(seconds=120))
    assert ticket and queue.apply(db, holder, ticket, "start")
    return Turn(db, holder, ticket, turn.broker), Checkpoints(
        db, holder, ticket, cp.store
    )


def legacy_scheduler(directory):
    revision = "e40e5ce8948486890d6cec001cabe31137dc8fbf"
    script = Path(directory) / "queue_before_pools.py"
    script.write_bytes(subprocess.check_output(
        ["git", "show", f"{revision}:app/scheduler/queue.py"], cwd=TESTS.parent
    ))
    return runpy.run_path(str(script))


def test_upgrade_live_pending():
    expected = migration_names(migrate.MIGRATIONS)
    with storage["cluster"](False), storage["db"]() as db, TemporaryDirectory() as tmp:
        for name in expected[:16]:
            (Path(tmp) / name).write_bytes((migrate.MIGRATIONS / name).read_bytes())
        with patch.object(migrate, "MIGRATIONS", Path(tmp)):
            assert migrate.migrate(db) == expected[:16]
        expert, broker = seed(db)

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

        old = legacy_scheduler(tmp)
        with (
            patch.multiple(queue, **{fn: old[fn] for fn in ("scan", "claim", "apply")}),
            patch("app.gateway.execution", old["execution"]),
            patch("app.checkpoints.execution", old["execution"]),
            patch("app.checkpoints.checkpoint_query", old["checkpoint_query"]),
            patch("app.checkpoints.read_checkpoint", old["read_checkpoint"]),
        ):
            turn, cp, _, state, rid, _ = prepare(db, expert, broker, duration=3, legacy=True)
            binding = turn.tools["get"]
            assert cp.save(1, {}, state, request_id=rid, on_publish=legacy)
        assert migrate.migrate(db) == expected[16:]
        assert migrate.migrate(db) == []
        assert db.execute(
            "SELECT request_id,writer_epoch FROM tool_call"
        ).fetchall() == [(rid, 1)]
        current, restored = takeover(db, turn, cp)
        saved = restored.restore()
        assert saved.state == state
        with current.authorized() as scope:
            ledger = Budget(current)
            ledger.restore(saved, 1)
            ledger.charge(scope)
            assert ledger.used == 2
        with pytest.raises(PermissionError):
            cp.restore()
        sql = "UPDATE tool_call SET started_at=clock_timestamp(),writer_epoch=%s"
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute(sql, (turn.epoch,))
        with current.authorized():
            assert db.execute(sql, (current.epoch,)).rowcount == 1


def test_new_agent_resumes_one_external_result():
    request = dict(
        op="infer",
        name="test",
        instructions="Only test.",
        message="Read",
        tools=[TOOL.declaration()],
    )
    saved = {}

    def before(dispatch):
        dispatch(request)
        saved.update(dispatch(dict(op="complete", text="", tool_calls=[CALL])))

    run_guest(before)
    state = verified_turn(
        saved, SimpleNamespace(name="test"), uuid4(), "Read", [MESSAGE], 1, "source"
    )
    state.receipts = {"call-a": "123"}
    item = dict(role="tool", tool_call_id="call-a", content="123")

    def after(dispatch):
        resumed = dict(request, agent_state=state.agent_state)
        with pytest.raises(ValueError):
            dispatch(dict(resumed, message="other"))
        assert dispatch(resumed) == {"reply_id": state.reply_id, "call_id": "call-a"}
        with pytest.raises(ValueError):
            dispatch(resumed)
        with pytest.raises(ValueError):
            dispatch(dict(op="feedback", reply_id="other", results=[item]))
        event = dict(op="feedback", reply_id=state.reply_id, results=[item])
        verify_feedback(dispatch(event), state, [MESSAGE, item])
        with pytest.raises(ValueError):
            dispatch(event)
        result = dispatch(dict(op="complete", text="123", tool_calls=[]))
        assert result["reply_id"] == state.reply_id

    run_guest(after)


@pytest.fixture(scope="module")
def lab():
    with storage["cluster"](False), storage["db"]() as db:
        migrate.migrate(db)
        yield db, *seed(db)


@pytest.fixture(scope="module")
def receipt(lab):
    db, expert, broker = lab
    turn, cp, prompt, state, rid, budget = prepare(db, expert, broker, duration=2)
    binding = turn.tools["get"]
    assert cp.save(
        1,
        {"dir/map": b"first"},
        state,
        request_id=rid,
        on_publish=lambda scope: seal(turn, scope, state, 1, rid, None, binding),
    )
    before = cp.restore()
    result = invoke(turn, cp, budget, 2, binding, state)
    current, vault = takeover(db, turn, cp)
    original, loaded = current.read()
    assert loaded == prompt and original == expert
    return current, vault, expert, prompt, before, result


def test_exact_receipt_replay_and_durable_count(receipt):
    turn, cp, expert, prompt, _, result = receipt
    budget = Budget(turn)
    resumed = restore(turn, cp, expert, prompt, budget)
    assert resumed.snapshot.state == result
    assert resumed.snapshot.files == {"dir/map": b"first"}
    assert resumed.prompt.step_no == 3 and resumed.prompt.request_no == 2
    assert budget.used == 2
    assert result.remaining is None and result.remaining_ms is None
    assert not cp.save(2, resumed.snapshot.files, result)
    different = deepcopy(result)
    different.receipts["call-a"] = "changed"
    with pytest.raises(Blocked):
        cp.save(2, resumed.snapshot.files, different)
    assert turn.db.execute(
        "SELECT count(*) FROM tool_call WHERE task_id=%s", (turn.key[1],)
    ).fetchone() == (1,)
    assert turn.db.execute(
        "SELECT count(*) FROM event WHERE task_id=%s AND kind='tool.finished'",
        (turn.key[1],),
    ).fetchone() == (1,)


@pytest.mark.parametrize(
    "case",
    [
        "old-head",
        "wrong-source",
        "old-reply",
        "wrong-request",
        "receipt",
        "no-receipt",
        "watermark",
        "remaining",
        "time",
        "wait",
        "wrong-message",
        "wrong-agent",
        "pending-input",
    ],
)
def test_reject_changed_recovery_state(receipt, case):
    turn, cp, expert, prompt, before, _ = receipt
    altered = cp.restore()
    state = altered.state
    if case == "old-head":
        altered = before
    elif case == "wrong-source":
        state.pending[0].source += "x"
    elif case == "old-reply":
        old = state.reply_id
        state.reply_id = "other"
        state.agent_state = json.loads(
            json.dumps(state.agent_state).replace(old, "other")
        )
        State.model_validate_json(state.model_dump_json())
    elif case == "wrong-request":
        state.context["request_id"] = str(uuid4())
    elif case == "receipt":
        state.receipts["call-a"] = "different"
    elif case == "no-receipt":
        state.receipts.clear()
    elif case == "watermark":
        state.watermark += 1
    elif case == "remaining":
        state.remaining = 1
    elif case == "time":
        state.remaining_ms = 0
    elif case == "wait":
        state.wait_version = 1
    elif case == "wrong-message":
        state.agent_state["context"][0]["content"][0]["text"] = "other"
    elif case == "wrong-agent":
        state.agent_name = "other"
    elif case == "pending-input":
        state.pending[0].input = "{}"
    with (
        patch.object(cp, "restore", return_value=altered),
        pytest.raises((Blocked, ValueError)),
    ):
        restore(turn, cp, expert, prompt, Budget(turn))


@pytest.mark.parametrize(
    "field", ["attempt_no", "revision_no", "version", "scope_id", "task_id"]
)
def test_wrong_dispatch_refused_before_object_read(receipt, field):
    turn, cp, *_ = receipt
    ticket = turn.ticket.model_copy(deep=True)
    value = getattr(ticket.offer.message, field)
    setattr(
        ticket.offer.message,
        field,
        str(int(value) + 1) if isinstance(value, str) else value + 1,
    )
    with (
        patch.object(cp.store, "get", side_effect=AssertionError("cross-scope access")),
        pytest.raises(PermissionError),
    ):
        Checkpoints(turn.db, turn.holder, ticket, cp.store).restore()


def test_private_path_and_version(receipt):
    turn, cp, *_ = receipt
    assert cp.restore("other") is None
    with pytest.raises(ValueError):
        cp.restore("../root")
    with pytest.raises(PermissionError):
        Checkpoints(turn.db, uuid4(), turn.ticket, cp.store).restore()
    with pytest.raises(Blocked):
        cp.save(2, {}, cp.restore().state, path="other")
    with (
        patch.object(cp.store, "get", side_effect=Blocked("missing object")),
        pytest.raises(Blocked),
    ):
        cp.restore()


def test_completed_model_requires_sealed_body(lab):
    db, expert, broker = lab
    first, cp, *_ = prepare(db, expert, broker, duration=1)
    turn, second = takeover(db, first, cp)
    with pytest.raises(ModelBlocked):
        restore(turn, second, *turn.read(), Budget(turn))
    assert db.execute(
        "SELECT count(*) FROM model_call WHERE task_id=%s", (turn.key[1],)
    ).fetchone() == (1,)


def test_unresolved_operation_uses_original_number(lab):
    db, expert, broker = lab
    first, cp, *_ = prepare(db, expert, broker, duration=1)
    resource = db.execute(
        "INSERT INTO resource(scope_id,kind,name) VALUES(1,'connection','original') RETURNING resource_id"
    ).fetchone()[0]
    db.execute(
        "INSERT INTO resource_version VALUES(1,%s,1,sha256('v1'),gen_random_uuid(),NULL)",
        (resource,),
    )
    pin = operations.Binding(resource, 1, uuid4(), uuid4(), uuid4())
    op = operations.issue(db, ADMIN, first.key[1], uuid4(), b"write", pin)
    operations.prepare(db, first.holder, first.ticket, op.business_key, 1)
    sent = []

    def send(original, body):
        sent.append((original, body))
        raise OSError

    operations.send(db, first.holder, first.ticket, op, 1, b"write", send)
    turn, second = takeover(db, first, cp)
    seen = []

    def check(original):
        seen.append(original.operation_id)
        return operations.Evidence(original, "unknown")

    with pytest.raises(UnknownOperation):
        restore(turn, second, *turn.read(), Budget(turn), check)
    token = uuid4()
    with pytest.raises(ModelBlocked):
        restore(
            turn,
            second,
            *turn.read(),
            Budget(turn),
            lambda key: operations.Evidence(key, "succeeded", token),
        )
    assert operations.read(db, ADMIN, op.operation_id).receipt_ref == token
    assert sent == [(op, b"write")] and seen == [op.operation_id]
    with pytest.raises(ValueError):
        operations.observe(db, op, operations.Evidence(op, "succeeded", uuid4()))


@pytest.mark.parametrize("field", ["owner", "format", "framework", "path", "step"])
def test_manifest_must_match_committed_edges(receipt, field):
    turn, cp, expert, prompt, *_ = receipt
    get = cp.store.get

    def swapped(key, digest, size):
        body = get(key, digest, size)
        if not key.startswith("manifest/"):
            return body
        doc = json.loads(body)
        if field == "owner":
            doc["owner"]["principal_id"] = "2"
        else:
            doc[field] = {
                "format": 2,
                "framework": "2.0.12",
                "path": "other",
                "step": 1,
            }[field]
        return json.dumps(
            doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()

    with patch.object(cp.store, "get", swapped), pytest.raises(Blocked):
        restore(turn, cp, expert, prompt, Budget(turn))


def test_revoked_tool_no_delivery(receipt):
    turn, cp, *_ = receipt
    turn.db.execute("UPDATE preset_tool SET revoked_at=clock_timestamp()")
    with pytest.raises(tools.Denied):
        restore(turn, cp, *turn.read(), Budget(turn))
