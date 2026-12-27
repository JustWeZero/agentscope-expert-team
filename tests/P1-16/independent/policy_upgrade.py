"""Verify 0019 registration defaults without changing existing policies or sessions."""

import json
import os
import secrets
import socket
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch
from zipfile import ZipFile

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import credentials, request
from lab import ROOT, client, cluster, migrate, role, setup_lab
from tests.migration_checks import migration_names

LEGACY = "96569a174c43e282bed1f510a9026e2c3ecb8273"
PREVIOUS = "0018_activity.sql"
TARGET = "0019_public_signup.sql"


def event(case, **data):
    if case == "upgrade":
        print(json.dumps({"case": case, **data}), flush=True)


@contextmanager
def archived_release():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        bundle = root / "release.zip"
        subprocess.run(
            ["git", "archive", "--format=zip", "-o", str(bundle), LEGACY, "app", "contracts", "db"],
            cwd=ROOT,
            check=True,
        )
        with ZipFile(bundle) as archive:
            archive.extractall(root)
        yield root


@contextmanager
def legacy_server(root, auth, key):
    with socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        number = port.getsockname()[1]
    url = f"http://127.0.0.1:{number}"
    env = {
        **os.environ, "DATABASE_URL": auth, "SETUP_KEY": key, "ALLOW_KEYLESS_SETUP": "0",
        "PYTHONUTF8": "1", "PYTHONPATH": str(root), "AET_WEB_DIST": str(root / "unused-web"),
    }
    proc = subprocess.Popen(
        [sys.executable, "-B", "-m", "uvicorn", "app.api:app",
         "--host", "127.0.0.1", "--port", str(number), "--no-access-log", "--log-level", "warning"],
        cwd=root, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        deadline = monotonic() + 15
        with httpx.Client(trust_env=False, timeout=1) as probe:
            while True:
                assert proc.poll() is None and monotonic() < deadline, "0018 API did not start"
                try:
                    if probe.get(url + "/api/v1/system/info").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                sleep(0.05)
        yield url
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=10)


def check_identity(previous, current):
    assert {name: current[name] for name in previous if name != "workspaces"} == {
        name: value for name, value in previous.items() if name != "workspaces"
    }
    assert [
        {name: row[name] for name in ("workspace_id", "kind")} for row in current["workspaces"]
    ] == previous["workspaces"]


def upgraded_organization(db, old, auth, policy, suffix):
    key = secrets.token_urlsafe(32)
    person = credentials("existing-member")
    with legacy_server(old, auth, key) as url, client(url) as owner, client(url) as member:
        original = request(event, owner, "setup", 201, credentials("owner") | {"setup_key": key})
        assert request(event, owner, "registration", 200) == {"mode": "closed"}
        request(event, owner, "registration", 200, {"mode": "open"})
        account = request(event, member, "register", 201, person)
        request(event, owner, "registration", 200, {"mode": policy})
        owner_cookie, member_cookie = owner.cookies, member.cookies
        assert request(event, owner, "me", 200) == original
        assert request(event, member, "me", 200) == account

    def sessions():
        return db.execute("""
            SELECT token_hash,org_id,principal_id,workspace_id,issued_at,expires_at
            FROM login_session ORDER BY principal_id
        """).fetchall()

    before = sessions()
    assert len(before) == 2
    assert db.execute("SELECT filename FROM schema_migrations ORDER BY version DESC LIMIT 1").fetchone() == (PREVIOUS,)
    assert migrate.migrate(db) == suffix and suffix[0] == TARGET
    assert migrate.migrate(db) == []
    assert sessions() == before
    db.execute((ROOT / "db/identity_grants.sql").read_text(encoding="utf8"))
    with setup_lab.server(auth, key) as url, client(url) as owner, client(url) as member:
        owner.cookies.update(owner_cookie)
        member.cookies.update(member_cookie)
        assert request(event, owner, "registration", 200) == {"mode": policy}
        check_identity(original, request(event, owner, "me", 200))
        check_identity(account, request(event, member, "me", 200))
        assert sessions() == before
        check_identity(account, request(event, member, "login", 200, person))
        event("upgrade", preserved_policy=policy, owner_session=200,
              member_session=200, member_login=200, upgraded_from=PREVIOUS)


def fresh_open():
    with cluster.cluster() as dsn, psycopg.connect(dsn, autocommit=True) as db:
        assert migrate.migrate(db) == migration_names(migrate.MIGRATIONS)
        auth = role(db, dsn, "aet_identity", "identity_grants.sql")
        key = secrets.token_urlsafe(32)
        with setup_lab.server(auth, key) as url, client(url) as owner, client(url) as guest:
            request(event, owner, "setup", 201, credentials("owner") | {"setup_key": key})
            assert request(event, guest, "registration", 200) == {"mode": "open"}
            assert request(event, guest, "register", 201, credentials("new-member"))["role"] == "member"
    event("upgrade", fresh_policy="open", fresh_member=201)


def verify():
    assert __debug__
    fresh_open()
    files = migration_names(migrate.MIGRATIONS)
    suffix = files[files.index(TARGET):]
    with archived_release() as old, cluster.cluster() as dsn:
        with psycopg.connect(dsn, autocommit=True) as template:
            archive = old / "db/migrations"
            assert migration_names(archive) == files[:files.index(TARGET)]
            with patch.object(migrate, "MIGRATIONS", archive):
                assert migrate.migrate(template) == files[:files.index(TARGET)]
            password = secrets.token_urlsafe(24)
            template.execute(sql.SQL("CREATE ROLE aet_identity LOGIN PASSWORD {}").format(
                sql.Literal(password),
            ))
            template.execute((old / "db/identity_grants.sql").read_text(encoding="utf8"))
            template_name = template.info.dbname
        with psycopg.connect(make_conninfo(dsn, dbname="postgres"), autocommit=True) as control:
            for mode in ("closed", "invite_only", "open"):
                name = "legacy_" + mode
                control.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(name), sql.Identifier(template_name),
                ))
                legacy_dsn = make_conninfo(dsn, dbname=name)
                auth = make_conninfo(legacy_dsn, user="aet_identity", password=password)
                with psycopg.connect(legacy_dsn, autocommit=True) as db:
                    upgraded_organization(db, old, auth, mode, suffix)
    print("PASS fresh open, existing policies, authenticated sessions, migration replay")


if __name__ == "__main__":
    verify()
