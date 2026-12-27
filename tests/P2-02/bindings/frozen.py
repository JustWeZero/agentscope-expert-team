"""Exercise immutable native releases through scoped identity and runner roles."""

import asyncio
import os
import secrets
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/e2e/p1/personal")]
import scenario as lab

from app import identity, runner, tools
from app.api import COOKIE
from app.catalog import presets
from app.catalog.releases import bindings
from app.catalog.space_models import for_execution
from app.models.broker import Broker, Connection
from app.models.gateway import Gateway
from app.skills.packages import Manifest
from app.storage import scoped
from app.tools import capabilities, native
from contracts.agents import AgentContent, Limits, NativeRef, ResourceRef
from contracts.models import Blocked
from contracts.tools.mcp import SkillRef

emit = lab.emit


@contextmanager
def caller(state, client=None):
    client = client or state.user
    db = state.identity
    with db.transaction():
        scope = identity.authenticate(db, client.cookies[COOKIE]).scope
        db.execute("SELECT set_config('app.scope_id',%s,true)", (str(scope.scope_id),))
        yield db, scope


def stage(state, definition, draft_id=None):
    with caller(state) as (_, scope), scoped(state.admin, scope) as db:
        if draft_id is None:
            agent_id, revision = db.execute(
                """INSERT INTO agent_draft(scope_id,kind,create_key,create_hash)
                   VALUES (%s,'native',%s,%s) RETURNING agent_id,revision""",
                (scope.scope_id, secrets.token_bytes(32), secrets.token_bytes(32)),
            ).fetchone()
        else:
            agent_id, revision = db.execute(
                """UPDATE agent_draft SET revision=revision+1 WHERE (scope_id,agent_id)=(%s,%s)
                   RETURNING agent_id,revision""",
                (scope.scope_id, draft_id),
            ).fetchone()
        db.execute(
            "INSERT INTO agent_draft_revision VALUES(%s,%s,%s,%s,%s)",
            (
                scope.scope_id,
                agent_id,
                revision,
                definition.name,
                Jsonb(definition.model_dump(mode="json")),
            ),
        )
        return agent_id


def freeze(state, definition, agent_id=None, version=1):
    agent_id = stage(state, definition, agent_id)
    with caller(state) as (db, scope):
        return agent_id, bindings.freeze(db, scope, agent_id, version, definition)


def resolve(state, scope, expert):
    with scoped(state.db, scope):
        gateway = for_execution(state.db, scope, expert, state.gateway)
        return presets.load(state.db, scope, expert, gateway.broker)


def publish(state, user, path, name):
    model = state.model
    model.model = name
    model.book.clear()
    data = {
        "model": name,
        "provider": lab.TARGET,
        "credential": model.secret,
        "protocol": "chat",
        "stream": True,
        "temperature": 0.0,
        "max_output_tokens": 256,
        "context_limit": model.context_limit,
    }
    draft = lab.post(user, path, data, 201)
    target = path + "/" + draft["id"]
    revision = {"version": draft["version"]}
    with patch.object(lab.Handler, "chat", lab.original_chat):
        assert lab.post(user, target + "/verify", revision)["status"] == "verified"
    assert len(model.book) == 2
    return lab.post(user, target + "/publish", revision)


def skill(state):
    user = state.user
    bundle = lab.integration.bundle("preload")
    preview = lab.post(user, lab.BASE + "/preview/bundle", bundle)
    package = lab.post(
        user,
        lab.BASE + "/bundle",
        bundle | {"fingerprint": preview["fingerprint"]},
        201,
    )
    active = lab.post(
        user, lab.BASE + "/" + package["package_id"] + "/publish", {"revision": 1}
    )
    return SkillRef(
        package_id=active["package_id"],
        version=1,
        name="note",
        fingerprint=active["skills"][0]["fingerprint"],
    )


def unavailable_cache(state, scope, definition):
    source = definition.tools[0]
    invalid = source.model_copy(update={"fingerprint": "0" * 64})
    with pytest.raises(identity.Rejected):
        freeze(state, definition.model_copy(update={"tools": [invalid]}))
    with caller(state) as (db, _):
        row = db.execute(
            """SELECT manifest FROM capability_release WHERE (scope_id,package_id,version)=(%s,%s,%s)""",
            (scope.scope_id, int(source.package_id), source.version),
        ).fetchone()
        original = Manifest.model_validate(row[0])
        lazy = original.tools[0].model_copy(update={"load": "lazy"})
        manifest = original.model_copy(update={"name": "on-demand", "tools": (lazy,)})
        pkg = capabilities.install(db, scope, manifest)
        active = capabilities.publish(db, scope, int(pkg["package_id"]), 1)
    ref = source.model_copy(update={"package_id": active["package_id"]})
    candidate = definition.model_copy(update={"tools": [ref], "skills": []})
    _, expert = freeze(state, candidate)
    state.expert = expert
    ticket = lab.submit(state, 1)
    with scoped(state.db, scope):
        cached = for_execution(state.db, scope, expert, state.gateway)
        catalog = capabilities.catalog(state.db, scope, (ref,))
        assert catalog["tools"] and "definition" not in catalog["tools"][0]
        assert "discover_capability" in tools.visible(state.db, scope, expert)
    state.user.patch(
        lab.BASE + "/" + ref.package_id,
        json={"revision": active["revision"], "enabled": False},
    ).raise_for_status()
    outcome = asyncio.run(
        runner.execute(
            SimpleNamespace(holder=ticket.holder), state.db, cached, state.store, ticket
        )
    )
    assert outcome == "authorization_changed", outcome
    assert not state.model.book and not state.numbers
    with scoped(state.db, scope):
        assert not capabilities.catalog(state.db, scope, (ref,))["tools"]
        with pytest.raises(capabilities.CapabilityDenied):
            capabilities.definition(state.db, scope, ref)
    emit(
        "lazy_revoked",
        wrong_fingerprint="rejected",
        cached_route=outcome,
        queries=len(state.numbers),
        posts=len(state.model.book),
    )


def exercise_personal(state):
    with caller(state) as (_, scope):
        tools, _ = capabilities.expert_refs(
            state.admin, scope, state.expert.resource_id, 1
        )
    (first,) = state.user.get("models").json()["models"]
    note = skill(state)

    def content(row, label, cap):
        return AgentContent(
            name="同名专家",
            responsibilities="核对编号" + label,
            instructions="只读查询" + label,
            input_description="一条记录",
            output_description="八位数字",
            model=ResourceRef(origin="personal", id=row["id"], version=row["version"]),
            tools=list(tools),
            skills=[note],
            limits=Limits(timeout_seconds=75, max_output_tokens=cap),
        )

    v1 = content(first, "甲", 96)
    draft, a = freeze(state, v1)
    second = publish(state, state.user, "models", "member-b")
    v2 = content(second, "乙", 512)
    _, b = freeze(state, v2, draft, 2)
    assert (
        a.resource_id == b.resource_id
        and a.binding_ref != b.binding_ref
        and a.model_id != b.model_id
    )
    with caller(state) as (db, _):
        assert not db.execute("SELECT * FROM available_presets()").fetchall()
    state.gateway = Gateway(Broker("live", []))
    for expert, row, source, limit in ((a, first, v1, 96), (b, second, v2, 256)):
        hydrated, route = resolve(state, scope, expert)
        assert hydrated == expert and route.model == row["model"]
        state.model.model = route.model
        state.expert = expert
        ticket = lab.submit(state, 1)
        lab.run(state, ticket)
        lab.check(state)
        for event in state.model.book:
            system = event["body"]["messages"][0]["content"]
            assert all(
                piece in system
                for piece in (
                    source.instructions,
                    source.responsibilities,
                    source.input_description,
                    source.output_description,
                    "Private fixture instructions",
                )
            )
            assert event["body"]["max_tokens"] == limit
        active = state.admin.execute(
            "SELECT active_ms FROM execution_budget WHERE task_id=%s", (state.task_id,)
        ).fetchone()[0]
        assert active == 75000
        emit(
            "personal",
            id=expert.resource_id,
            version=expert.version,
            model=route.model,
            cap=limit,
            active_ms=active,
            queries=len(state.numbers),
            posts=len(state.model.book),
        )
    lab.post(
        state.user, "models/" + first["id"] + "/disable", {"version": first["version"]}
    )
    with pytest.raises(Blocked):
        resolve(state, scope, a)
    assert resolve(state, scope, b)[1].model == second["model"]
    unavailable_cache(state, scope, v2)
    state.user.patch(
        lab.BASE + "/" + note.package_id, json={"revision": 2, "enabled": False}
    ).raise_for_status()
    with pytest.raises(Blocked):
        resolve(state, scope, b)
    with pytest.raises(identity.Rejected):
        freeze(state, v2)
    assert not state.model.book and not state.numbers
    emit(
        "withdrawn",
        old="model_disabled",
        current="skill_disabled",
        resend=len(state.model.book),
    )
    return v1


def exercise_shared(state, owner, personal):
    space = publish(state, owner, "space-models", "workspace-shared")
    ref = ResourceRef(origin="shared", id=space["id"], version=space["version"])
    content = AgentContent(name="成员私有", model=ref, instructions="只答已核对")
    with pytest.raises(identity.Rejected):
        freeze(state, content)
    account = state.user.get("auth/me").json()
    (public,) = [space for space in account["workspaces"] if space["kind"] == "public"]
    lab.post(state.user, "auth/workspace", {"workspace_id": public["workspace_id"]})
    with caller(state) as (_, scope):
        state.admin.execute(
            "INSERT INTO queue_policy VALUES(1,%s,true,20,20,'sandbox')",
            (scope.workspace_id,),
        )
    with pytest.raises(identity.Rejected):
        freeze(state, personal)
    draft, expert = freeze(state, content)
    assert resolve(state, scope, expert)[1].model == space["model"]
    with caller(state, owner) as (db, other):
        assert not bindings.disable(db, other, expert.resource_id, 1)
        with pytest.raises(identity.Rejected):
            bindings.freeze(db, other, draft, 1, content)
    with pytest.raises(Blocked):
        resolve(state, other, expert)
    state.expert = expert

    def reply(self, generation, _text, _call, stream):
        assert (
            self.authorized()
            and self.server.book[-1]["body"]["model"] == space["model"]
        )
        lab.original_chat(self, generation, "已核对", None, stream)

    with patch.object(lab.Handler, "chat", reply):
        lab.run(state, lab.submit(state, 0))
    assert (
        state.user.get(state.path).json()["answer"] == "已核对"
        and len(state.model.book) == 1
    )
    lab.post(
        owner, "space-models/" + space["id"] + "/disable", {"version": space["version"]}
    )
    with pytest.raises(Blocked):
        resolve(state, scope, expert)
    emit("shared", model=space["model"], posts=1, scope_rejected=True, disabled=True)


def exercise_preset(state):
    with caller(state) as (_, scope):
        route = Connection(scope, uuid4(), "fixture", "deterministic", "deterministic")
        broker = Broker("deterministic", [(route, None)])
        original = presets.publish(
            state.admin, lab.dual.SCOPE, broker, route, context_limit=4096
        )
    state.gateway = Gateway(broker)
    ref = ResourceRef(
        origin="preset", id=str(original.model_id), version=original.model_version
    )
    content = AgentContent(
        name="同名专家", model=ref, tools=[NativeRef(name="calculate")]
    )
    _, one = freeze(state, content)
    _, two = freeze(state, content)
    assert one.resource_id != two.resource_id
    with caller(state) as (db, _):
        assert db.execute("SELECT agent_id FROM available_presets()").fetchall() == [
            (original.resource_id,)
        ]
        assert bindings.disable(db, scope, one.resource_id, one.version)
        assert not bindings.disable(db, scope, one.resource_id, one.version)
    assert resolve(state, scope, original) == (original, route)
    assert resolve(state, scope, two) == (two, route)
    with scoped(state.db, scope):
        assert list(native.visible(state.db, scope, two)) == ["calculate"]
    with pytest.raises(Blocked):
        resolve(state, scope, one)
    state.admin.execute(
        "UPDATE model_binding SET revoked_at=clock_timestamp() WHERE resource_id=%s",
        (original.resource_id,),
    )
    with pytest.raises(Blocked):
        resolve(state, scope, two)
    emit("preset", copies=2, legacy_valid=True, disabled=True)


def main():
    accounts = {name: lab.integration.credentials(name) for name in ("owner", "member")}
    with (
        patch.object(lab.integration, "credentials", accounts.__getitem__),
        lab.fixture() as state,
        lab.dual.web["client"](state.url) as owner,
        psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as db,
    ):
        state.identity = db
        lab.post(owner, "auth/login", accounts["owner"])
        personal = exercise_personal(state)
        exercise_shared(state, owner, personal)
        exercise_preset(state)
    emit("PASS")


if __name__ == "__main__":
    main()
