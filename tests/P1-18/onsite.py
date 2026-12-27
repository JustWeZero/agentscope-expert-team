"""X04 on the loopback API, including an in-flight expiry and a live SSE reset."""

import hashlib
import secrets
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone

from workload import (
    FILE, KEYS, ME, MESSAGE, SCOPED, SNAP, STREAM, api, credentials, environment, issue, lab,
)


def check(result, status, code=None):
    assert result.status_code == status, (result.request.url.path, status, result.status_code)
    assert result.headers["cache-control"] == "no-store"
    if code:
        error = result.json()["error"]
        assert error["code"] == code and error["request_id"] == result.headers["x-request-id"]
        assert MESSAGE not in result.text and "content-disposition" not in result.headers
    return result


def rejected(client, cause, emit):
    for path in (ME, SNAP, STREAM, SCOPED, SCOPED + "/stream", FILE):
        headers = {"Last-Event-ID": "1"} if path.endswith("/stream") else {}
        response = check(client.get(path, headers=headers), 401, "unauthenticated")
        emit("denied", cause=cause, path=path, request_id=response.headers["x-request-id"])


def read(client, emit, role):
    snapshot = check(client.get(SCOPED), 200).json()
    assert snapshot["message"] == MESSAGE
    result = check(client.get(FILE), 200)
    assert result.headers["content-disposition"] == 'attachment; filename="task-1.json"'
    assert result.json() == snapshot
    emit("download", role=role, size=len(result.content), request_id=result.headers["x-request-id"],
         sha256=hashlib.sha256(result.content).hexdigest())


def substitution(client, emit, role):
    for path in (SCOPED, SCOPED + "/stream", FILE):
        for field, target in (("organizations", "2"), ("workspaces", "2")):
            altered = path.replace(field + "/1/", field + "/" + target + "/")
            check(client.get(altered), 403, "forbidden")
    emit("path_denials", role=role, organization="2", workspace="2", count=6)


def invalid_issuance(owner, anonymous, emit):
    check(anonymous.post(KEYS, json=issue()), 401, "unauthenticated")
    check(owner.post(KEYS, json=issue(), headers={"X-Workspace-Id": "2"}), 403, "forbidden")
    check(owner.post(KEYS, json=issue(), headers={"X-Expected-Principal-Id": "2"}), 403, "forbidden")
    check(owner.post(KEYS, json=issue(), headers={"Origin": "https://other.test"}), 403, "unsafe_request")
    check(owner.post(KEYS, json=issue(seconds=-60)), 422, "invalid_expiry")
    for field in (
        {"name": " "}, {"name": "a\0b"}, {"name": "x" * 81},
        {"expires_at": "2099-01-01T12:00:00"}, {"expires_at": 4102444800},
        {"expires_at": "4102444800"}, {"expires_at": "bad"}, {"expires_at": None},
        {"workspace_id": "2"}, {"principal_id": "2"}, {"org_id": "2"},
    ):
        check(owner.post(KEYS, json=issue() | field), 422, "invalid_input")
    assert check(owner.get(KEYS), 200).json()["keys"] == []
    emit("invalid_issuance", count=16, issued=0)


def expiry_boundary(db, owner, bearer, emit):
    value = issue("short-lived", 5)
    result = check(owner.post(KEYS, json=value), 201).json()
    bearer.headers["Authorization"] = "Bearer " + result["token"]
    read(bearer, emit, "expiring")
    check(bearer.post(KEYS, json=issue()), 403, "session_required")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            db.execute("SELECT FROM personal_api_key WHERE key_id=%s FOR UPDATE", (result["key_id"],))
            pending = pool.submit(bearer.get, ME)
            deadline = time.monotonic() + 3
            while not db.execute("""
                SELECT EXISTS (SELECT FROM pg_stat_activity
                  WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid)) AND usename='aet_identity')
            """).fetchone()[0]:
                assert not pending.done() and time.monotonic() < deadline
                db.execute("SELECT pg_stat_clear_snapshot()")
                time.sleep(0.02)
            remaining = db.execute("""
                SELECT extract(epoch FROM expires_at-clock_timestamp()) FROM personal_api_key
                WHERE key_id=%s
            """, (result["key_id"],)).fetchone()[0]
            assert remaining > 0
            expires_at = datetime.fromisoformat(result["expires_at"])
            deadline = time.monotonic() + float(remaining) + 3
            expired = db.execute("SELECT clock_timestamp()").fetchone()[0]
            while expired < expires_at and time.monotonic() < deadline:
                time.sleep(0.02)
                expired = db.execute("SELECT clock_timestamp()").fetchone()[0]
            assert expired >= expires_at, "Database clock did not reach expiry before unlock"
        response = check(pending.result(), 401, "unauthenticated")
    emit("boundary", key_id=result["key_id"], expires=result["expires_at"], unlocked=expired,
         remaining_at_block_s=remaining, request_id=response.headers["x-request-id"])
    rejected(bearer, "expired_key", emit)
    metadata = check(owner.get(KEYS), 200).json()["keys"]
    assert metadata[0]["status"] == "expired" and len(metadata) == 2


def run(name):
    with (
        environment(name) as (url, db, owner, account, emit),
        lab.client(url) as bearer,
        lab.client(url) as member,
        lab.client(url) as session,
    ):
        invalid_issuance(owner, bearer, emit)
        other = check(member.post("auth/register", json=credentials("member")), 201).json()
        assert other["workspace_id"] == "1" and other["role"] == "member"
        expires = (datetime.now(UTC) + timedelta(hours=1)).astimezone(timezone(timedelta(hours=5, minutes=45)))
        response = check(owner.post(KEYS, json={"name": "  report  ", "expires_at": expires.isoformat()}), 201)
        record = response.json()
        secret = record.pop("token")
        assert record["name"] == "report" and record["workspace_id"] == "1"
        assert datetime.fromisoformat(record["expires_at"]) == expires and record["status"] == "active"
        listing = check(owner.get(KEYS), 200)
        assert secret not in listing.text and listing.json()["keys"] == [record]
        stored = db.execute("SELECT token_hash FROM personal_api_key").fetchone()[0]
        assert stored == hashlib.sha256(secret.encode()).digest()
        assert db.execute("""
            SELECT NOT has_table_privilege('aet_tasks','personal_api_key','SELECT')
               AND NOT has_column_privilege('aet_identity','personal_api_key','expires_at','UPDATE')
               AND NOT has_column_privilege('aet_identity','personal_api_key','token_hash','UPDATE')
               AND NOT has_table_privilege('aet_identity','personal_api_key','DELETE')
        """).fetchone()[0]
        emit("issued", metadata=record, requested=expires, only_digest=True, grants_checked=True)
        key = KEYS + "/" + record["key_id"]
        bearer.headers["Authorization"] = "Bearer " + secret
        user = check(bearer.get(ME), 200).json()
        assert user["email"] == account["email"] and len(user["workspaces"]) == 1
        assert check(member.get(KEYS), 200).json()["keys"] == []
        check(member.delete(key), 404, "not_found")
        for path in (SNAP, STREAM, FILE):
            check(member.get(path), 404, "not_found")
        for action in ("get", "delete", "post"):
            path = key if action == "delete" else KEYS
            check(bearer.request(action, path, json=issue() if action == "post" else None), 403, "session_required")
        check(bearer.post("auth/workspace", json={"workspace_id": "2"}), 403, "session_required")
        check(owner.post(KEYS, json=issue(), headers=bearer.headers), 403, "session_required")
        for header in ("Bearer invalid", "Basic invalid", "Bearer " + owner.cookies[api.COOKIE]):
            check(owner.get(ME, headers={"Authorization": header}), 401, "unauthenticated")
        check(owner.get(ME, headers=[("Authorization", bearer.headers["authorization"])] * 2),
              401, "unauthenticated")
        session.cookies.set(api.COOKIE, secret)
        check(session.get(ME), 401, "unauthenticated")
        emit("isolation", owner=1, other=other["principal_id"], workspace=1, role=other["role"])
        for client, role in ((owner, "session"), (bearer, "key")):
            read(client, emit, role)
            substitution(client, emit, role)
        check(owner.post("auth/workspace", json={"workspace_id": "2"}), 200)
        check(owner.get(FILE), 403, "forbidden")
        read(bearer, emit, "key_after_browser_switch")
        check(owner.post("auth/workspace", json={"workspace_id": "1"}), 200)
        db.execute("UPDATE membership SET enabled=false WHERE scope_id=1")
        check(bearer.get(ME), 403, "forbidden")
        check(bearer.get(FILE), 403, "forbidden")
        db.execute("UPDATE membership SET enabled=true WHERE scope_id=1")
        with bearer.stream("GET", SCOPED + "/stream") as stream:
            check(stream, 200)
            lines = stream.iter_lines()
            assert "task.submitted" in next(line for line in lines if line.startswith("data:"))
            revoke = check(owner.delete(key), 204)
            final = list(lines)
            assert "event: reset" in final and "access_lost" in "".join(final)
            assert "event: task" not in final
            emit("reset", stream=stream.headers["x-request-id"], revoke=revoke.headers["x-request-id"])
        check(owner.delete(key), 204)
        assert check(owner.get(KEYS), 200).json()["keys"][0]["status"] == "revoked"
        check(owner.get(FILE, headers=bearer.headers), 401, "unauthenticated")
        rejected(bearer, "revoked_key", emit)
        expiry_boundary(db, owner, bearer, emit)
        token = secrets.token_urlsafe(32)
        db.execute("""
            INSERT INTO login_session(token_hash,org_id,principal_id,workspace_id,issued_at,expires_at)
            VALUES (%s,1,1,1,statement_timestamp()-interval '1 hour',statement_timestamp())
        """, (hashlib.sha256(token.encode()).digest(),))
        session.cookies.set(api.COOKIE, token)
        rejected(session, "expired_session", emit)
        session.cookies.clear()
        session.cookies.update(owner.cookies)
        check(owner.post("auth/logout", json={}), 204)
        rejected(session, "logged_out", emit)


if __name__ == "__main__":
    run(sys.argv[1])
