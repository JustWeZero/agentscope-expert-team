"""G07: migrate a populated 0025 catalog on disposable PostgreSQL."""

import json
import os
import secrets
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-16"), str(ROOT / "tests/P1-20/protocol")]
import lab
from auth import credentials
from peer import peer

from app import identity
from app.api import COOKIE
from app.catalog import presets
from app.models import releases
from app.models.broker import Broker, Connection
from app.storage import Scope, migrate, scoped
from contracts.models import Blocked
from tests.migration_checks import migration_names

PREVIOUS = "0025_recovery.sql"
SPACE = "0026_space_models.sql"


def stage_previous(db, source, files):
    names = files[: files.index(PREVIOUS) + 1]
    with TemporaryDirectory() as folder:
        staged = Path(folder)
        for name in names:
            (staged / name).write_bytes((source / name).read_bytes())
        with patch.object(migrate, "MIGRATIONS", staged):
            assert migrate.migrate(db) == names
    return names


def login_role(db, dsn, name, grants):
    password = secrets.token_urlsafe(24)
    db.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
        sql.Identifier(name), sql.Literal(password),
    ))
    db.execute(grants)
    return make_conninfo(dsn, user=name, password=password)


def scope_for(db, account, workspace):
    return Scope(*db.execute(
        """SELECT scope_id,org_id,workspace_id,principal_id FROM membership
           WHERE (org_id,workspace_id,principal_id)=(%s,%s,%s)""",
        (account["org_id"], workspace, account["principal_id"]),
    ).fetchone())


def state(db):
    return {
        "personal": db.execute("""SELECT id,scope_id,provider,model,version,status,
            route_ref,credential_version,base,sealed FROM model_release ORDER BY id""").fetchall(),
        "preset": db.execute("""SELECT b.scope_id,b.resource_id,b.version,b.binding_ref,
            b.model_id,b.model_version,b.mode,r.content_hash,m.content_hash,m.binding_ref
            FROM model_binding b JOIN resource_version r USING(scope_id,resource_id,version)
            JOIN resource_version m ON (m.scope_id,m.resource_id,m.version)=(b.scope_id,b.model_id,b.model_version)
            ORDER BY b.scope_id,b.resource_id,b.version""").fetchall(),
    }


def exercise(service):
    target = dict(id="local-vllm", label="本地升级夹具", base=service.base)
    files = migration_names(migrate.MIGRATIONS)
    assert files[files.index(PREVIOUS) + 1] == SPACE
    identity_grants = (ROOT / "db/identity_grants.sql").read_text(encoding="utf8")
    release_marker = "GRANT SELECT,INSERT ON space_resource TO aet_identity;"
    assert release_marker in identity_grants
    runner_grants = (ROOT / "db/runner_grants.sql").read_text(encoding="utf8")
    runner_marker = "GRANT SELECT ON space_reference,space_release TO aet_runner;"
    assert runner_marker in runner_grants
    with (
        patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32),
                   AET_MODEL_TARGETS=json.dumps([target])),
        lab.cluster.cluster() as dsn,
        psycopg.connect(dsn, autocommit=True) as db,
    ):
        previous = stage_previous(db, migrate.MIGRATIONS, files)
        db.execute("CREATE ROLE aet_scheduler")
        for name in ("scheduler", "model", "checkpoint"):
            db.execute((ROOT / f"db/{name}_grants.sql").read_text(encoding="utf8"))
        auth = login_role(db, dsn, "aet_identity", identity_grants.split(release_marker, 1)[0])
        tasks = lab.role(db, dsn, "aet_tasks", "task_grants.sql")
        runner = login_role(db, dsn, "aet_runner", runner_grants.split(runner_marker, 1)[0])
        setup_key = secrets.token_urlsafe(24)
        with (
            patch.dict(os.environ, TASK_DATABASE_URL=tasks),
            lab.setup_lab.server(auth, setup_key) as url,
            lab.client(url) as owner,
            lab.client(url) as member,
            psycopg.connect(auth, autocommit=True) as auth_db,
            psycopg.connect(runner, autocommit=True) as runner_db,
        ):
            def call(browser, path, body=None, status=200):
                response = browser.request("GET" if body is None else "POST", path, json=body)
                assert (service.secret not in response.text and service.base not in response.text)
                assert response.status_code == status, (path, status, response.status_code)
                return response.json()

            def switch(browser, wid):
                assert call(browser, "auth/workspace", {"workspace_id": wid})["workspace_id"] == wid

            def publish_model(browser, directory, secret):
                service.secret = secret
                record = call(browser, directory, dict(
                    provider="local-vllm", credential=secret, model=service.model,
                    protocol="chat", context_limit=2048, max_output_tokens=384,
                ), 201)
                path = directory + "/" + record["id"]
                version = {"version": record["version"]}
                checked = call(browser, path + "/verify", version)
                assert checked["status"] == "verified", checked["reason"]
                published = call(browser, path + "/publish", version)
                assert published["status"] == "published"
                return published

            def personal_route(browser, record, secret):
                with auth_db.transaction():
                    account = identity.authenticate(auth_db, browser.cookies[COOKIE])
                    releases.require_personal(auth_db, account)
                    gateway, route = releases.published(auth_db, account.scope, int(record["id"]), record["version"])
                    assert gateway.broker.authorize(route).get_secret_value() == secret
                    return route

            root = call(owner, "auth/setup", credentials("owner") | {"setup_key": setup_key}, 201)
            guest = call(member, "auth/register", credentials("member"), 201)
            public = root["workspace_id"]
            root_private, guest_private = (
                next(row["workspace_id"] for row in person["workspaces"] if row["kind"] == "personal")
                for person in (root, guest)
            )
            root_scope = scope_for(db, root, public)
            guest_scope = scope_for(db, guest, public)
            preset_key = SecretStr(secrets.token_hex(24))
            preset_route = Connection(
                guest_scope, uuid4(), "local-vllm", service.model, "live",
                service.base + "/chat/completions", uuid4(),
            )
            preset_broker = Broker("live", [(preset_route, preset_key)], local_vllm_port=service.server_port)
            preset = presets.publish(db, root_scope, preset_broker, preset_route, name=service.model, context_limit=2048)
            message = SimpleNamespace(resource_id=preset.resource_id, version=preset.version, binding_ref=preset.binding_ref)

            def old_preset():
                with scoped(runner_db, guest_scope):
                    expert, route = presets.load(runner_db, guest_scope, message, preset_broker)
                    assert expert == preset and route == preset_route
                    assert preset_broker.authorize(route) == preset_key
                with scoped(runner_db, root_scope):
                    try:
                        presets.load(runner_db, root_scope, message, preset_broker)
                    except Blocked as exc:
                        assert exc.code == "binding_invalid"
                    else:
                        raise AssertionError("another principal loaded the preset copy")
                assert [item["resource_id"] for item in call(member, "conversations")["experts"]] == [
                    str(preset.resource_id),
                ]
                assert call(owner, "conversations")["experts"] == []

            old_preset()
            switch(owner, root_private)
            switch(member, guest_private)
            owner_keys = [secrets.token_hex(24), secrets.token_hex(24)]
            member_key = secrets.token_hex(24)
            owner_versions = [publish_model(owner, "models", key) for key in owner_keys]
            owned = publish_model(member, "models", member_key)
            assert [row["version"] for row in owner_versions] == [1, 2]
            assert owned["version"] == 1
            personal = [
                (owner, row, token, personal_route(owner, row, token))
                for row, token in zip(owner_versions, owner_keys, strict=True)
            ]
            personal.append((member, owned, member_key, personal_route(member, owned, member_key)))
            for row in owner_versions:
                call(member, "models/" + row["id"], status=404)
            call(owner, "models/" + owned["id"], status=404)
            before = state(db)
            assert len(before["personal"]) == 3 and len(before["preset"]) == 1

            assert migrate.migrate(db) == files[len(previous):]
            assert migrate.migrate(db) == []
            db.execute(identity_grants)
            db.execute(runner_grants)
            assert db.execute("SELECT count(*) FROM space_release").fetchone() == (0,)
            assert state(db) == before
            for browser, row, token, expected in personal:
                assert personal_route(browser, row, token) == expected
            for row in owner_versions:
                call(member, "models/" + row["id"], status=404)
            call(owner, "models/" + owned["id"], status=404)
            call(member, "space-models", status=403)

            switch(owner, public)
            switch(member, public)
            old_preset()
            shared = publish_model(owner, "space-models", secrets.token_hex(24))
            path = "space-models/" + shared["id"]
            assert call(member, "space-models")["models"] == [shared]
            call(member, path + "/disable", {"version": shared["version"]}, 403)
            reference = call(member, path + "/bind", {"version": shared["version"]})
            assert reference["resource_id"] != str(preset.resource_id)
            assert call(member, path + "/bind", {"version": shared["version"]}) == reference
            assert {row["resource_id"] for row in call(member, "conversations")["experts"]} == {
                str(preset.resource_id), reference["resource_id"],
            }
            assert db.execute("SELECT count(*) FROM space_reference").fetchone() == (1,)
            after_shared = state(db)
            assert after_shared["personal"] == before["personal"]
            assert [row for row in after_shared["preset"] if row[1] == preset.resource_id] == before["preset"]
            switch(member, guest_private)
            call(member, path, status=403)
            assert call(member, "models")["models"] == [owned]
    print(json.dumps({
        "case": "PASS", "from": previous[-1], "through": files[-1], "space_migration": SPACE,
        "personal_versions_retained": 3, "preset_copies_retained": 1,
        "shared_references": 1, "cross_scope_denied": True,
    }), flush=True)


if __name__ == "__main__":
    assert __debug__
    with peer() as service:
        service.context_limit = 2048
        exercise(service)
