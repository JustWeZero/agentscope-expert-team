"""Verify 0019 against the previous release and a fresh installation."""

import json
import secrets
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import credentials, request
from lab import ROOT, client, cluster, environment, migrate, role, setup_lab

TARGET = "0019_public_signup.sql"


def event(case, **data):
    if case == "upgrade":
        print(json.dumps({"case": case, **data}))


def previous_schema(db):
    with TemporaryDirectory() as folder:
        staged = Path(folder)
        for migration in sorted(migrate.MIGRATIONS.glob("*.sql"))[:18]:
            (staged / migration.name).write_bytes(migration.read_bytes())
        with patch.object(migrate, "MIGRATIONS", staged):
            applied = migrate.migrate(db)
            assert len(applied) == 18 and applied[-1] == "0018_activity.sql"


def upgraded_organization(db, auth, policy):
    key = secrets.token_urlsafe(32)
    with setup_lab.server(auth, key) as url, client(url) as owner, client(url) as member:
        original = request(event, owner, "setup", 201, credentials("owner") | {"setup_key": key})
        assert request(event, owner, "registration", 200) == {"mode": "closed"}
        request(event, owner, "registration", 200, {"mode": "open"})
        person = credentials("existing-member")
        account = request(event, member, "register", 201, person)
        request(event, owner, "registration", 200, {"mode": policy})

        assert migrate.migrate(db)[0] == TARGET
        assert migrate.migrate(db) == []
        assert request(event, owner, "registration", 200) == {"mode": policy}
        assert request(event, owner, "me", 200) == original
        assert request(event, member, "me", 200) == account
        assert request(event, member, "login", 200, person) == account
        event("upgrade", preserved_policy=policy, owner_session=200, member_session=200, member_login=200)


def verify():
    with environment("independent-fresh-policy-" + uuid4().hex[:8]) as (url, _, key, emit):
        with client(url) as owner, client(url) as guest:
            request(emit, owner, "setup", 201, credentials("owner") | {"setup_key": key})
            assert request(emit, guest, "registration", 200) == {"mode": "open"}
            assert request(emit, guest, "register", 201, credentials("new-member"))["role"] == "member"

    with cluster.cluster() as dsn:
        with psycopg.connect(dsn, autocommit=True) as template:
            previous_schema(template)
            template_name = template.info.dbname
        maintenance_dsn = make_conninfo(dsn, dbname="postgres")
        with psycopg.connect(maintenance_dsn, autocommit=True) as control:
            auth = None
            for mode in ("closed", "invite_only", "open"):
                name = "legacy_" + mode
                control.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(name), sql.Identifier(template_name)
                ))
                legacy_dsn = make_conninfo(dsn, dbname=name)
                with psycopg.connect(legacy_dsn, autocommit=True) as legacy:
                    if auth is None:
                        auth = role(legacy, legacy_dsn, "aet_identity", "identity_grants.sql")
                    else:
                        legacy.execute((ROOT / "db/identity_grants.sql").read_text(encoding="utf8"))
                    upgraded_organization(legacy, make_conninfo(auth, dbname=name), mode)
    print("PASS fresh open, existing policies, authenticated sessions, migration replay")


if __name__ == "__main__":
    verify()
