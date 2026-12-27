"""Exercise workspace and personal key revocation through the loopback API."""

import json
import os
import secrets
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from time import monotonic, sleep
from unittest.mock import patch

import psycopg
from onsite import check
from workload import KEYS, ME, credentials, issue, lab


@contextmanager
def environment():
    subprocess.run(
        ["docker", "image", "inspect", lab.cluster.PG],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    with lab.cluster.cluster() as dsn, psycopg.connect(dsn, autocommit=True) as db:
        applied = lab.migrate.migrate(db)
        assert lab.migrate.migrate(db) == []
        auth = lab.role(db, dsn, "aet_identity", "identity_grants.sql")
        tasks = lab.role(db, dsn, "aet_tasks", "task_grants.sql")
        setup_key = secrets.token_urlsafe(32)
        with (
            patch.dict(os.environ, TASK_DATABASE_URL=tasks),
            lab.setup_lab.server(auth, setup_key) as url,
        ):
            record("environment", postgres=db.info.server_version, migrations=applied)
            yield url, db, setup_key


def record(case, **fields):
    print(json.dumps(dict(case=case, **fields)), flush=True)


def issue_key(stack, url, browser):
    result = check(browser.post(KEYS, json=issue()), 201).json()
    bearer = stack.enter_context(lab.client(url))
    bearer.headers["Authorization"] = "Bearer " + result.pop("token")
    return result["key_id"], bearer


def check_active(bearer, workspace):
    context = check(bearer.get(ME), 200).json()
    assert context["workspace_id"] == workspace
    assert [row["workspace_id"] for row in context["workspaces"]] == [workspace]


def check_revoked(bearer, snapshot):
    for path in (ME, "conversations", snapshot):
        check(bearer.get(path), 401, "unauthenticated")


def wait_for_blocked(db, blocker, pending):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        assert not pending.done()
        db.execute("SELECT pg_stat_clear_snapshot()")
        row = db.execute(
            """
            SELECT pid FROM pg_stat_activity
            WHERE usename='aet_identity' AND %s=ANY(pg_blocking_pids(pid))
            """,
            (blocker,),
        ).fetchone()
        if row:
            return row[0]
        sleep(0.02)
    raise AssertionError("The expected database lock wait did not occur")


def concurrent_removal(db, browser, target, bearer, workspace, principal):
    with ThreadPoolExecutor(max_workers=2) as pool:
        with db.transaction():
            db.execute(
                "SELECT FROM membership WHERE workspace_id=%s AND principal_id=%s FOR UPDATE",
                (workspace, principal),
            )
            removal = pool.submit(browser.delete, target)
            removal_pid = wait_for_blocked(db, db.info.backend_pid, removal)
            auth = pool.submit(bearer.get, ME)
            wait_for_blocked(db, removal_pid, auth)
        check(removal.result(timeout=5), 204)
        check(auth.result(timeout=5), 401, "unauthenticated")
    record("concurrent_removal", lock_wait_observed=True, removal=204, authentication=401)


def run():
    assert __debug__
    with environment() as (url, db, setup_key), ExitStack() as stack:
        owner, member, stale = [stack.enter_context(lab.client(url)) for _ in range(3)]
        root = check(owner.post("auth/setup", json=credentials("owner") | {"setup_key": setup_key}), 201).json()
        person = credentials("member")
        account = check(member.post("auth/register", json=person), 201).json()
        uid = account["principal_id"]
        org = root["org_id"]

        def create(name):
            return check(owner.post("spaces", json={"name": name}), 201).json()["workspace_id"]

        def join(workspace):
            check(owner.post(f"spaces/{workspace}/invitations", json={"principal_id": uid}), 201)
            context = check(member.post("auth/login", json=person), 200).json()
            assert context["workspace_id"] == workspace

        def select(workspace):
            check(owner.post("auth/workspace", json={"workspace_id": workspace}), 200)

        other, shared = create("another workspace"), create("shared workspace")
        join(other)
        other_member_id, other_member = issue_key(stack, url, member)
        select(other)
        other_owner_id, other_owner = issue_key(stack, url, owner)
        join(shared)
        member_id, old = issue_key(stack, url, member)
        select(shared)
        owner_id, owner_key = issue_key(stack, url, owner)
        old_headers = {"X-Workspace-Id": shared, "X-Expected-Principal-Id": uid}
        members = f"spaces/{shared}/members"
        target = members + "/" + uid
        snapshot = f"organizations/{org}/workspaces/{shared}/tasks/1/snapshot.json"
        stale.cookies.update(member.cookies)
        check(stale.get(members, headers=old_headers), 200)
        check_active(old, shared)

        for role in ("admin", "member"):
            check(owner.patch(target, json={"role": role}), 204)
            check_active(old, shared)

        for enabled, status in ((False, 403), (True, 200)):
            db.execute(
                "UPDATE membership SET enabled=%s WHERE workspace_id=%s AND principal_id=%s",
                (enabled, shared, uid),
            )
            check(old.get(ME), status, "forbidden" if not enabled else None)
        record("temporary_suspension", denied=403, restored=200, role_update_preserved_key=True)

        concurrent_removal(db, owner, target, old, shared, uid)
        check(stale.get(members, headers=old_headers), 403, "forbidden")
        check_revoked(old, snapshot)
        check_active(owner_key, shared)
        check_active(other_member, other)
        check_active(other_owner, other)

        join(shared)
        check(stale.get(members, headers=old_headers), 401, "unauthenticated")
        check(member.get(members, headers=old_headers), 200)
        check_revoked(old, snapshot)
        metadata = check(member.get(KEYS), 200).json()["keys"]
        assert next(key for key in metadata if key["key_id"] == member_id)["status"] == "revoked"
        member_new_id, member_new = issue_key(stack, url, member)
        check_active(member_new, shared)
        record("rejoined", stale_page_before=403, stale_session_after=401, old_key=401, new_key=200)

        check(owner.post(f"spaces/{shared}/archive", json={}), 204)
        check(member.get(members, headers=old_headers), 403, "forbidden")
        for bearer in (old, member_new, owner_key):
            check_revoked(bearer, snapshot)
        check_active(other_member, other)
        check_active(other_owner, other)
        rows = db.execute(
            "SELECT key_id::text, revoked_at IS NOT NULL FROM personal_api_key"
        ).fetchall()
        assert dict(rows) == {member_id: True, member_new_id: True, owner_id: True,
                              other_member_id: False, other_owner_id: False}
        record("archived", stale_page=403, archived_keys=401, other_workspace_keys=200)
    record("PASS")


if __name__ == "__main__":
    run()
