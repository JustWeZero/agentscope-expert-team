"""Exercise the production auth routes against one disposable installation."""

import secrets
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from lab import client, environment
from app.identity import token_hash
from browser import counts


def credentials(name):
    return {"email": f"{name}@example.test", "password": "Local7" + secrets.token_hex(12)}


def request(emit, client, path, expected, body=None, reason=None, **kwargs):
    method = "PATCH" if path == "registration" and body else ("GET" if body is None else "POST")
    start = time.perf_counter()
    response = client.request(method, "auth/" + path, json=body, **kwargs)
    elapsed = 1000 * (time.perf_counter() - start)
    data = response.json() if response.content else {}
    outcome = data.get("error", {}).get("code")
    request_id = response.headers["x-request-id"]
    emit(
        "api", path=path, expected=expected, actual=response.status_code,
        reason=outcome, expected_reason=reason, request_id=request_id,
        role=data.get("role"), mode=data.get("mode"), invitation_id=data.get("invitation_id"),
        email=(body or {}).get("email"), ms=elapsed,
    )
    assert response.headers["cache-control"] == "no-store"
    assert (response.status_code, outcome) == (expected, reason), (path, response.status_code, outcome)
    if reason:
        assert data["error"]["request_id"] == request_id
        assert "set-cookie" not in response.headers
    for field in ("invite_token", "password", "setup_key"):
        if (body or {}).get(field):
            assert body[field] not in response.text
    return data


def invitation(emit, owner, user, role="member"):
    issued = request(
        emit, owner, "invitations", 201,
        {"email": " " + user["email"].upper() + " ", "role": role},
    )
    assert issued["email"] == user["email"] and issued["role"] == role
    delta = datetime.fromisoformat(issued["expires_at"]) - datetime.fromisoformat(issued["issued_at"])
    assert delta.total_seconds() == 86400
    emit(
        "invitation", invitation_id=issued["invitation_id"], email=issued["email"],
        role=role, issued_at=issued["issued_at"], expires_at=issued["expires_at"],
    )
    return issued["invitation_id"], user | {"invite_token": issued["invite_token"]}


def ledger(db, emit, invitation_id, expected):
    row = db.execute(
        """
        SELECT i.email, i.role, i.redeemed_by, i.redeemed_at, count(a.principal_id)
        FROM registration_invitation i LEFT JOIN local_account a
            ON (a.org_id,a.principal_id,a.email)=(i.org_id,i.redeemed_by,i.email)
        WHERE i.invitation_id=%s GROUP BY i.invitation_id
        """,
        (invitation_id,),
    ).fetchone()
    emit(
        "redemption", invitation_id=invitation_id, email=row[0], role=row[1],
        principal_id=row[2], at=row[3], accounts=row[4], expected=expected, totals=counts(db),
    )
    assert row[4] == expected and bool(row[2]) == bool(row[3]) == bool(expected)


def wait_blocked(db, parent):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        blocked = db.execute(
            "SELECT pid FROM pg_stat_activity WHERE usename='aet_identity' AND %s=ANY(pg_blocking_pids(pid))",
            (parent,),
        ).fetchone()
        if blocked:
            return blocked[0]
        time.sleep(0.01)
    raise AssertionError("No database request waiting on test lock")


def pause(db):
    db.execute("""
        CREATE FUNCTION pause_signup() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(1601);
            RETURN NEW;
        END $$;
        CREATE TRIGGER pause_signup AFTER INSERT ON login_session
            FOR EACH ROW EXECUTE FUNCTION pause_signup();
        SELECT pg_advisory_lock(1601);
    """)


def release(db):
    assert db.execute("SELECT pg_advisory_unlock(1601)").fetchone()[0]


def resume(db):
    db.execute("DROP TRIGGER pause_signup ON login_session; DROP FUNCTION pause_signup()")


def interrupt(db, emit, guest, number, body):
    before = counts(db)
    pause(db)
    with ThreadPoolExecutor(1) as pool:
        attempt = pool.submit(request, emit, guest, "register", 503, body, "unavailable")
        try:
            pid = wait_blocked(db, db.info.backend_pid)
            assert db.execute("SELECT pg_terminate_backend(%s,5000)", (pid,)).fetchone()[0]
            emit("interrupt", blocked_after="login_session", pid=pid)
        finally:
            release(db)
        attempt.result()
    resume(db)
    ledger(db, emit, number, 0)
    assert counts(db) == before


def verify(name):
    with (
        environment(name) as (url, db, key, emit),
        client(url) as owner, client(url) as guest,
        client(url) as member, client(url) as admin,
    ):
        first = credentials("owner")
        user = credentials("new")
        target = {"email": user["email"], "role": "member"}
        assert guest.get("system/info").json() == {
            "setup_state": "required", "setup_key_required": True,
            "setup_email_verification_required": False,
        }
        request(emit, guest, "register", 409, user, "setup_required")
        request(emit, guest, "registration", 409, reason="setup_required")
        request(emit, guest, "setup", 403, first, "invalid_setup_key")
        request(emit, guest, "setup", 403, first | {"setup_key": "incorrect"}, "invalid_setup_key")
        assert not any(counts(db).values())
        original = request(emit, owner, "setup", 201, first | {"setup_key": key})
        assert original["role"] == "owner" and original["is_owner"]
        assert request(emit, guest, "registration", 200) == {"mode": "open"}
        request(emit, guest, "invitations", 401, target, "unauthenticated")
        request(emit, guest, "registration", 401, {"mode": "open"}, "unauthenticated")
        request(emit, owner, "registration", 422, {"mode": "unknown"}, "invalid_input")
        request(emit, owner, "registration", 403, {"mode": "open"}, "unsafe_request",
                headers={"Origin":"https://other.example.test"})
        request(emit, owner, "invitations", 422, target | {"role": "owner"}, "invalid_input")
        request(emit, owner, "invitations", 422, target | {"email": "bad"}, "invalid_email")
        request(emit, guest, "register", 422, user | {"role": "admin"}, "invalid_input")
        request(emit, guest, "register", 422, user | {"is_owner": True}, "invalid_input")
        request(emit, guest, "register", 422, user | {"password": "letters"}, "invalid_password")
        request(emit, guest, "register", 422, user | {"email": "bad"}, "invalid_email")
        request(emit, guest, "register", 403, user | {"invite_token":"invalid-token"}, "invalid_invite")
        normal = request(emit, member, "register", 201, user)
        assert normal["role"] == "member" and not normal["is_owner"]
        assert [w["kind"] for w in normal["workspaces"]] == ["public", "personal"]
        assert normal["workspace_id"] == original["workspace_id"]
        assert normal["workspaces"][1] != original["workspaces"][1]
        assert request(emit, member, "me", 200) == normal
        owner_space = original["workspaces"][1]["workspace_id"]
        member_space = normal["workspaces"][1]["workspace_id"]
        request(emit, member, "workspace", 403, {"workspace_id": owner_space}, "forbidden")
        request(emit, owner, "workspace", 403, {"workspace_id": member_space}, "forbidden")
        emit("default_access", owner=original, member=normal, invite_supplied=False)
        before = counts(db)
        request(emit, guest, "register", 409, user | {"email": user["email"].upper()}, "account_exists")
        request(emit, owner, "invitations", 409, target, "account_exists")
        request(emit, member, "registration", 403, {"mode":"closed"}, "registration_forbidden")
        request(emit, member, "invitations", 403, target, "registration_forbidden")
        assert counts(db) == before
        request(emit, owner, "registration", 200, {"mode": "closed"})
        assert request(emit, guest, "registration", 200) == {"mode": "closed"}
        request(emit, guest, "register", 403, credentials("blocked"), "registration_closed")
        request(emit, owner, "invitations", 403, target, "registration_closed")
        request(emit, owner, "registration", 200, {"mode": "invite_only"})
        chosen = credentials("administrator")
        number, body = invitation(emit, owner, chosen, "admin")
        request(emit, guest, "register", 403, chosen, "invite_required")
        request(emit, guest, "register", 403, body | {"email":"wrong@example.test"}, "invalid_invite")
        request(emit, guest, "register", 422, body | {"role": "admin"}, "invalid_input")
        request(emit, owner, "registration", 200, {"mode": "closed"})
        request(emit, guest, "register", 403, body, "registration_closed")
        ledger(db, emit, number, 0)
        assert request(emit, guest, "login", 200, user) == normal
        request(emit, guest, "logout", 204, {})
        request(emit, owner, "registration", 200, {"mode": "invite_only"})
        expired = credentials("expired")
        raw = secrets.token_urlsafe(32)
        expired_id, issued, end = db.execute("""
            INSERT INTO registration_invitation(token_hash,org_id,issued_by,email,role,issued_at,expires_at)
            SELECT %s,org_id,principal_id,%s,'member',statement_timestamp()-interval '24 hours',
                statement_timestamp() FROM principal WHERE is_owner
            RETURNING invitation_id,issued_at,expires_at
        """, (token_hash(raw), expired["email"])).fetchone()
        emit("expiry", invitation_id=expired_id, issued_at=issued, expires_at=end)
        request(emit, guest, "register", 403, expired | {"invite_token":raw}, "invalid_invite")
        ledger(db, emit, expired_id, 0)
        interrupt(db, emit, guest, number, body)
        elevated = request(emit, admin, "register", 201, body | {"email":chosen["email"].upper()})
        assert elevated["role"] == "admin" and not elevated["is_owner"]
        ledger(db, emit, number, 1)
        request(emit, guest, "register", 403, body, "invalid_invite")
        request(emit, admin, "registration", 200, {"mode": "open"})
        request(emit, guest, "register", 403, body, "invalid_invite")
        ledger(db, emit, number, 1)
        next_id, second = invitation(emit, admin, credentials("another"))
        request(emit, owner, "registration", 200, {"mode": "closed"})
        request(emit, guest, "register", 403, second, "registration_closed")
        assert request(emit, guest, "login", 200, chosen) == elevated
        ledger(db, emit, next_id, 0)
        assert counts(db) == dict(
            organizations=1, principals=3, owners=1, accounts=3, workspaces=4, memberships=6, sessions=4,
        )
        emit("final", totals=counts(db), external_requests=0)


if __name__ == "__main__":
    verify(sys.argv[1])
