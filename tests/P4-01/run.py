"""Migrate a disposable database, operate the CLI and call a real private-CA MCP endpoint."""

import asyncio
import json
import logging
import os
import platform
import secrets
import statistics
import subprocess
import sys
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from site_fixture import secure_site

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-06")]
import cluster
from app.connectors import security
from app.storage import Scope, scoped
from app.storage.migrate import migrate


def emit(case, **values):
    print(json.dumps(dict(case=case, **values), ensure_ascii=False), flush=True)


@contextmanager
def installation():
    with cluster.cluster() as dsn, psycopg.connect(dsn, autocommit=True) as db:
        versions = migrate(db)
        assert "0067_mcp_credentials.sql" in versions
        db.execute("CREATE ROLE aet_identity")
        db.execute((ROOT / "db/identity_grants.sql").read_text("utf8"))
        db.execute("""
            INSERT INTO organization DEFAULT VALUES;
            INSERT INTO principal(org_id,is_owner) VALUES (1,true),(1,false);
            INSERT INTO workspace(org_id,kind) VALUES (1,'public'),(1,'shared');
            INSERT INTO membership(org_id,workspace_id,principal_id,is_admin)
                VALUES(1,1,1,true),(1,1,2,false),(1,2,2,false);
        """)
        emit("environment", head=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
             python=platform.python_version(), platform=platform.platform(), postgres=db.info.server_version,
             image=cluster.PG, migrations=len(versions), role="aet_identity")
        with psycopg.connect(dsn, autocommit=True) as user:
            user.execute("SET ROLE aet_identity")
            yield db, user, dsn


admin, member, other = Scope(1, 1, 1, 1), Scope(2, 1, 1, 2), Scope(3, 1, 2, 2)


def cli(dsn, *args, secret=None, expected=0):
    command = [sys.executable, "-m", "ops.credentials", *map(str, args)]
    if secret:
        command.append("--stdin")
    start = perf_counter()
    run = subprocess.run(command, input=secret, capture_output=True, cwd=ROOT, encoding="utf8",
                         env={**os.environ, "DATABASE_URL": dsn, "PYTHONUTF8": "1"}, timeout=30)
    elapsed = round((perf_counter() - start) * 1000, 3)
    assert all(value not in run.stdout + run.stderr + str(command)
               for value in [secret, os.environ["AET_MASTER_KEY"], dsn] if value)
    assert run.returncode == expected, (run.returncode, run.stdout, run.stderr)
    if args[0] != "inspect":
        emit("X34-cli", action=args[0], exit=run.returncode, elapsed_ms=elapsed,
             output=(run.stdout or run.stderr).strip())
    return run.stdout.strip(), elapsed


def metric(case, times, **fields):
    emit(case, samples_ms=times, median_ms=statistics.median(times),
         range_ms=[min(times), max(times)], **fields)


def deny():
    raise PermissionError("operation not authorized")


async def exercise(db, user, dsn, site):
    url = site.url
    token, second = site.tokens
    identity, _ = cli(dsn, "inspect")
    args = ("--database", identity, "--scope", 2, "--endpoint", url)
    db.execute("CREATE DATABASE wrong_target")
    wrong_dsn = make_conninfo(dsn, dbname="wrong_target")
    with psycopg.connect(wrong_dsn, autocommit=True) as wrong:
        migrate(wrong)
        wrong.execute("INSERT INTO organization DEFAULT VALUES")
        cli(wrong_dsn, "create", *args, secret=token, expected=2)
        assert wrong.execute("SELECT count(*) FROM mcp_credential").fetchone() == (0,)
    cli(dsn, "create", *args, secret=token)
    args += ("--credential", 1, "--version", 1, "--subject", site.subject)
    row = db.execute("SELECT sealed,ca_digest FROM mcp_credential").fetchone()
    assert token.encode() not in row[0]
    fingerprint = row[1]
    with scoped(user, member):
        assert security.check(user, member, url, 1, 1) == fingerprint
        with pytest.raises(security.SecurityError):
            security.store(user, member, url, token, shared=True)
    with scoped(user, admin):
        assert user.execute("SELECT count(*) FROM mcp_credential").fetchone() == (0,)
        shared = security.store(user, admin, url, token, shared=True)
    with scoped(user, other):
        assert user.execute("SELECT count(*) FROM mcp_credential").fetchone() == (0,)
    with scoped(user, member):
        with pytest.raises(security.SecurityError):
            security.check(user, member, url, shared, 1)
        assert security.check(user, member, url, shared, 1, shared=True) == fingerprint
    db.execute("UPDATE membership SET is_admin=false WHERE scope_id=1")
    with scoped(user, admin), pytest.raises(security.SecurityError):
        security.store(user, admin, url, token, shared=True)
    emit("X34-01", personal_visible_to_admin=False, shared_visible_cross_workspace=False,
         demoted_admin_create=False, shared_without_scope=False, secret_in_row=False)

    async with security.session(user, member, url, shared, 1, shared=True) as peer:
        assert (await peer.list_tools())[0].name == "lookup"
        assert peer.subject == site.subject and peer.protocol_version == "2025-06-18"
        with pytest.raises(PermissionError):
            await peer.call_tool("lookup", {}, authorize=deny)
        assert "tools/call" not in site.events
        result = await peer.call_tool("lookup", {}, authorize=lambda: None)
        assert result.structured_content["quantity"] == len(site.events)
    assert site.events == ["initialize", "notifications/initialized", "tools/list", "tools/call"]
    emit("X34-02", methods=site.events, unauthorized_calls=0, authorized_calls=1)

    async def verify(subject=site.subject, digest=fingerprint):
        return await security.verify(user, member, url, 1, 1, fingerprint=digest, subject=subject)

    def count():
        return site.events.count("tools/call")

    before = len(site.events)
    assert not (await verify(digest="wrong")).same_endpoint
    assert len(site.events) == before
    site.subject = None
    assert not (await verify()).same_subject
    site.subject = "different"
    assert not (await verify()).same_subject
    site.subject = "internal-user"
    assert (await verify()).same_subject
    emit("X34-03", wrong_endpoint_requests=0, missing_subject=False, different_subject=False, matching=True)

    for fault in ("redirect", "echo"):
        before = len(site.events)
        site.fault = fault
        with pytest.raises(security.SecurityError) as error:
            await verify()
        assert token not in str(error.value)
        assert site.events[before:] == ["initialize"]
        emit("X34-04", fault=fault, methods=site.events[before:], business=0, error=error.value.code)
    site.fault = None
    before = len(site.events)
    loop = asyncio.get_running_loop()
    with patch.object(loop, "getaddrinfo", return_value=[
        (0, 0, 0, "", ("127.0.0.1", 443)), (0, 0, 0, "", ("8.8.8.8", 443)),
    ]), pytest.raises(security.SecurityError):
        await verify()
    with patch.dict(os.environ, AET_MCP_TARGETS=json.dumps([dict(site.policy, certificate_sha256="0"*64)])):
        with pytest.raises(security.SecurityError):
            await verify()
        with scoped(user, member):
            wrong_cert = security.store(user, member, url, token)
        with pytest.raises(security.SecurityError):
            async with security.session(user, member, url, wrong_cert, 1):
                raise AssertionError("unexpectedly connected")
    with patch.dict(os.environ, AET_MCP_TARGETS=json.dumps([site.policy, dict(site.policy, endpoint=url+"-other")])):
        with scoped(user, member), pytest.raises(security.SecurityError):
            security.check(user, member, url+"-other", 1, 1)
    assert len(site.events) == before
    emit("X34-05", mixed_dns_requests=0, changed_address_requests=0, wrong_certificate_requests=0)

    cli(dsn, "rotate", *args, secret=secrets.token_hex(32), expected=2)
    cli(dsn, "rotate", *args[:-1], "another", secret=second, expected=2)
    assert (await verify()).same_subject
    assert db.execute("SELECT version,revoked_at FROM mcp_credential WHERE credential_id=1").fetchall() == [(1,None)]
    db.execute("""ALTER TABLE mcp_credential ADD CONSTRAINT fail_rotation CHECK (version=1)""")
    cli(dsn, "rotate", *args, secret=second, expected=2)
    db.execute("ALTER TABLE mcp_credential DROP CONSTRAINT fail_rotation")
    assert (await verify()).same_subject
    emit("X34-06", failed_new_auth=True, original_subject_rejected=True,
         failed_write_rolled_back=True, old_version_active=True)

    times = []
    before = len(site.events)
    for _ in range(5):
        output, elapsed = cli(dsn, "verify", *args, "--fingerprint", fingerprint)
        assert output.count("True") == 2
        times.append(elapsed)
    assert site.events[before:] == ["initialize", "notifications/initialized", "tools/list"] * 5, site.events[before:]
    metric("X34-07", times, commands=5, handshakes=5, business=0)
    times = []
    for _ in range(7):
        started = perf_counter()
        async with security.session(user, member, url, 1, 1) as peer:
            times.append(round((perf_counter() - started) * 1000, 3))
            assert peer.subject == site.subject
    metric("X34-08", times, handshakes=7, business=0)
    async with security.session(user, member, url, 1, 1) as peer:
        cli(dsn, "rotate", *args, secret=second)
        with pytest.raises(security.SecurityError):
            await peer.call_tool("lookup", {}, authorize=lambda: None)
    assert db.execute("""SELECT version, revoked_at IS NOT NULL FROM mcp_credential
                         WHERE credential_id=1 ORDER BY version""").fetchall() == [(1,True), (2,False)]
    site.tokens[:] = [second]
    async with security.session(user, member, url, 1, 2) as peer:
        assert peer.subject == site.subject
    assert count() == 1
    emit("X34-09", version=2, stale_requests=0, total_business=count(), methods=site.events)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run with assertions enabled")
    output = StringIO()
    logging.basicConfig(stream=output, level=logging.INFO, force=True)
    with installation() as databases, TemporaryDirectory() as folder, secure_site(folder) as site:
        master = secrets.token_hex(32)
        tokens = site.tokens[:]
        with patch.dict(os.environ, AET_MASTER_KEY=master, AET_MCP_TARGETS=json.dumps([site.policy]),
                        HTTPS_PROXY="http://127.0.0.1:1", NO_PROXY=""):
            asyncio.run(exercise(*databases, site))
        assert not any(secret in output.getvalue() for secret in [master, *tokens])
        emit("PASS", logs_redacted=True, proxy_bypassed=True)
