"""Exercise variable management and live lease-bound redemption without network tools."""

import os
import runpy
import secrets
import sys
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-18")]

from cross_revocation import check, credentials, environment, lab, record
from app.catalog.presets import publish
from app.gateway import Turn
from app.gateway.variables import Invocation, VariableDenied, placeholder, redeem
from app.models.broker import Broker, Connection
from app.runner.tools import seal
from app.storage import Scope

NAME = "X07_TOKEN"
HOST = "adapter.example"
OTHER_HOST = "other.example"
URL = "settings/variables"


def pending_fixture():
    # P1-12 and P1-06 use different cluster modules under the same short name.
    cluster = sys.modules.pop("cluster")
    try:
        return runpy.run_path(str(ROOT / "tests/P1-15/c/test_recovery.py"))
    finally:
        sys.modules["cluster"] = cluster


@contextmanager
def worker(db):
    db.execute("CREATE ROLE aet_scheduler")
    db.execute((ROOT / "db/scheduler_grants.sql").read_text(encoding="utf8"))
    dsn = lab.role(db, make_conninfo(**db.info.get_parameters(), password=db.info.password),
                   "aet_runner", "runner_grants.sql")
    with psycopg.connect(dsn, autocommit=True) as runner:
        assert runner.execute("SELECT current_user").fetchone() == ("aet_runner",)
        yield runner


def actor_scope(db, identity):
    values = (identity["org_id"], identity["workspace_id"], identity["principal_id"])
    return Scope(*db.execute(
        """SELECT scope_id,org_id,workspace_id,principal_id FROM membership
           WHERE (org_id,workspace_id,principal_id)=(%s,%s,%s)""",
        values,
    ).fetchone())


def expert(db, publisher, scope, fixture):
    route = Connection(scope, uuid4(), "fixture", "fixed", "deterministic")
    broker = Broker("deterministic", [(route, None)])
    release = publish(
        db, publisher, broker, route, context_limit=2048, tools=[(fixture["TOOL"], {"code": "123"})]
    )
    return release, broker


def active_call(db, runner, scope, fixture, release, broker, host):
    prepare = fixture["prepare"]
    with patch.dict(prepare.__globals__, ADMIN=scope):
        turn, checkpoint, _, state, request_id, _ = prepare(db, release, broker)
    binding = turn.tools["get"]
    assert checkpoint.save(
        1, {}, state, request_id=request_id,
        on_publish=lambda current: seal(turn, current, state, 1, request_id, None, binding),
    )
    with turn.authorized():
        assert turn.db.execute(
            """UPDATE tool_call SET started_at=clock_timestamp()
               WHERE (scope_id,task_id,attempt_no)=(%s,%s,%s)""",
            turn.key,
        ).rowcount == 1
    return Turn(runner, turn.holder, turn.ticket, broker), Invocation(
        state.reply_id, state.pending[0].id, host,
    )


def create(browser, kind, value, workspace, *hosts):
    result = check(browser.post(URL, json={
        "scope": kind, "name": NAME, "value": value,
        "grants": [{"workspace_id": workspace, "host": host} for host in hosts],
    }), 201)
    assert value not in result.text
    return result.json()


def run():
    assert __debug__
    fixture = pending_fixture()
    with (
        patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32)),
        environment() as (url, db, setup_key),
        lab.client(url) as owner,
        lab.client(url) as member,
        worker(db) as runner,
    ):
        root = check(owner.post("auth/setup", json=credentials("owner") | {"setup_key": setup_key}), 201).json()
        guest = check(member.post("auth/register", json=credentials("member")), 201).json()
        workspace = root["workspace_id"]
        other_workspace = next(s["workspace_id"] for s in root["workspaces"] if s["kind"] == "personal")
        db.execute("INSERT INTO queue_policy VALUES (1,%s,true,20,20,'sandbox')", (workspace,))
        public_value, personal_value, rotated_value, owner_value = [secrets.token_hex(20) for _ in range(4)]

        check(member.post(URL, json={
            "scope": "preset", "name": NAME, "value": personal_value,
            "grants": [{"workspace_id": workspace, "host": HOST}],
        }), 403, "preset_forbidden")
        check(member.post(URL, json={
            "scope": "personal", "name": NAME, "value": personal_value,
            "grants": [{"workspace_id": other_workspace, "host": HOST}],
        }), 403, "forbidden")
        check(member.post(URL, json={
            "scope": "personal", "name": NAME, "value": personal_value,
            "grants": [{"workspace_id": workspace, "host": "*.example"}],
        }), 422)
        preset = create(owner, "preset", public_value, workspace, OTHER_HOST)
        local = create(member, "personal", personal_value, workspace, HOST)
        private = create(owner, "personal", owner_value, workspace, HOST)
        assert {row["variable_id"] for row in check(member.get(URL), 200).json()["variables"]} == {
            local["variable_id"], preset["variable_id"],
        }
        assert check(member.delete(URL + f"/{private['variable_id']}?version=1"), 404)
        assert db.execute("""
            SELECT NOT has_column_privilege('aet_identity','runtime_variable_grant','ciphertext','SELECT')
            AND NOT has_table_privilege('aet_tasks','runtime_variable_reference','SELECT')
        """).fetchone()[0]
        record("management", private=True, metadata_only=True, roles_checked=True)

        owner_scope, guest_scope = actor_scope(db, root), actor_scope(db, guest)
        release, broker = expert(db, owner_scope, guest_scope, fixture)
        first, invoke = active_call(db, runner, guest_scope, fixture, release, broker, HOST)
        other = Invocation(invoke.reply_id, invoke.call_id, OTHER_HOST)
        with pytest.raises(VariableDenied):
            placeholder(first, other, NAME)
        ref = placeholder(first, invoke, NAME)
        assert ref == placeholder(first, invoke, NAME)
        samples = []
        for _ in range(5):
            start = perf_counter_ns()
            assert redeem(first, invoke, ref).get_secret_value() == personal_value
            samples.append((perf_counter_ns() - start) / 1_000_000)
        assert "**********" == str(redeem(first, invoke, ref))
        with pytest.raises(VariableDenied):
            redeem(first, other, ref)

        other_release, other_broker = expert(db, owner_scope, owner_scope, fixture)
        separate, independent = active_call(db, runner, owner_scope, fixture, other_release, other_broker, HOST)
        with pytest.raises(VariableDenied):
            redeem(separate, independent, ref)
        own_ref = placeholder(separate, independent, NAME)
        assert redeem(separate, independent, own_ref).get_secret_value() == owner_value
        with pytest.raises(VariableDenied):
            redeem(first, Invocation(invoke.reply_id, "other-call", HOST), ref)

        path = URL + "/" + local["variable_id"]
        rotation = dict(version=1, value=rotated_value, grants=local["grants"])
        new = check(member.patch(path, json=rotation), 200).json()
        assert new["version"] == 2
        check(member.patch(path, json=rotation), 409, "variable_changed")
        with pytest.raises(VariableDenied):
            redeem(first, invoke, ref)
        with pytest.raises(VariableDenied):
            placeholder(first, invoke, NAME)
        assert db.execute(
            """SELECT redemptions FROM runtime_variable_reference
               WHERE scope_id=%s AND task_id=%s""",
            first.key[:2],
        ).fetchone() == (6,)
        record("rotation", stale_successes=0, idempotent_reference=True, samples_ms=samples)

        second, pending = active_call(db, runner, guest_scope, fixture, release, broker, HOST)
        fresh = placeholder(second, pending, NAME)
        assert redeem(second, pending, fresh).get_secret_value() == rotated_value
        for _ in range(2):
            check(member.delete(path + "/grant", params={
                "version": 2, "workspace_id": workspace, "host": HOST,
            }), 204)
        with pytest.raises(VariableDenied):
            redeem(second, pending, fresh)
        assert db.execute(
            "SELECT redemptions FROM runtime_variable_reference WHERE scope_id=%s AND task_id=%s",
            second.key[:2],
        ).fetchone() == (1,)

        third, later = active_call(db, runner, guest_scope, fixture, release, broker, OTHER_HOST)
        with pytest.raises(VariableDenied):
            placeholder(third, later, NAME)
        check(member.delete(path + "?version=2"), 204)
        with pytest.raises(VariableDenied):
            redeem(second, pending, fresh)
        with pytest.raises(VariableDenied):
            placeholder(third, Invocation(later.reply_id, later.call_id, HOST), NAME)
        fallback = placeholder(third, later, NAME)
        assert redeem(third, later, fallback).get_secret_value() == public_value
        assert redeem(separate, independent, own_ref).get_secret_value() == owner_value
        check(owner.post("auth/workspace", json={"workspace_id": other_workspace}), 200)
        elsewhere = actor_scope(db, check(owner.get("auth/me"), 200).json())
        db.execute("INSERT INTO queue_policy VALUES (1,%s,true,20,20,'sandbox')", (other_workspace,))
        other_release, other_broker = expert(db, owner_scope, elsewhere, fixture)
        elsewhere_turn, elsewhere_call = active_call(
            db, runner, elsewhere, fixture, other_release, other_broker, OTHER_HOST,
        )
        with pytest.raises(VariableDenied):
            placeholder(elsewhere_turn, elsewhere_call, NAME)
        db.execute("UPDATE membership SET enabled=false WHERE scope_id=%s", (guest_scope.scope_id,))
        with pytest.raises(PermissionError):
            redeem(third, later, fallback)
        record("revocation", after_revoke_successes=0, explicit_fallback=True,
               other_user_retained=True, other_workspace_denied=True, membership_revoked=True)
    record("PASS")


if __name__ == "__main__":
    run()
