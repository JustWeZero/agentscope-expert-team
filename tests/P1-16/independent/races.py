"""Exercise conflicting registrations against the production ASGI routes."""

import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import counts, credentials, invitation, request
from lab import client, environment


def wait_for_blocked(db, count):
    deadline = monotonic() + 8
    while monotonic() < deadline:
        db.execute("SELECT pg_stat_clear_snapshot()")
        waiting = db.execute("""
            SELECT count(*) FROM pg_stat_activity
            WHERE usename='aet_identity' AND cardinality(pg_blocking_pids(pid)) > 0
        """).fetchone()[0]
        if waiting == count:
            return
        sleep(0.02)
    raise AssertionError(f"Expected {count} blocked identity requests, saw {waiting}")


def hold_invitations(db, numbers):
    assert len(db.execute("""
        SELECT invitation_id FROM registration_invitation
        WHERE invitation_id=ANY(%s) FOR UPDATE
    """, ([int(number) for number in numbers],)).fetchall()) == len(numbers)


def outcome(emit, case, response):
    error = response.json().get("error", {}).get("code")
    assert response.headers["cache-control"] == "no-store"
    emit(case, status=response.status_code, code=error, request_id=response.headers["x-request-id"])
    return response.status_code, error


def compete(url, db, emit, owner, owner_personal, *, same_token):
    user = credentials("single-code" if same_token else "same-address")
    first, form_a = invitation(emit, owner, user)
    second, form_b = (first, form_a) if same_token else invitation(emit, owner, user)
    form_b = form_b | {"email": " " + user["email"].upper() + " "}
    before = counts(db)

    with client(url) as guest_a, client(url) as guest_b, ThreadPoolExecutor(2) as pool:
        with db.transaction():
            hold_invitations(db, {first, second})
            futures = [
                pool.submit(guest_a.post, "auth/register", json=form_a),
                pool.submit(guest_b.post, "auth/register", json=form_b),
            ]
            wait_for_blocked(db, 2)
        results = [job.result() for job in futures]
        expected_loser = (403, "invalid_invite") if same_token else (409, "account_exists")
        case = "single_token" if same_token else "two_tokens_same_address"
        assert sorted(outcome(emit, case, result) for result in results) == [(201, None), expected_loser]

        for guest, result in zip((guest_a, guest_b), results, strict=True):
            if result.status_code == 201:
                member = request(emit, guest, "me", 200)
                assert member == result.json() and member["role"] == "member"
                assert member["email"] == user["email"]
                assert [space["kind"] for space in member["workspaces"]] == ["public", "personal"]
                request(emit, guest, "workspace", 403, {"workspace_id": owner_personal}, "forbidden")
                request(emit, guest, "registration", 403, {"mode": "open"}, "registration_forbidden")
            else:
                assert "set-cookie" not in result.headers
                request(emit, guest, "me", 401, reason="unauthenticated")

    increments = {"principals": 1, "accounts": 1, "workspaces": 1, "memberships": 2, "sessions": 1}
    assert counts(db) == {key: value + increments.get(key, 0) for key, value in before.items()}
    assert db.execute("""
        SELECT count(*) FROM registration_invitation i JOIN local_account a
            ON (a.org_id,a.principal_id,a.email)=(i.org_id,i.redeemed_by,i.email)
        WHERE i.invitation_id=ANY(%s) AND i.redeemed_at IS NOT NULL
    """, ([int(first), int(second)],)).fetchone() == (1,)
    emit("race_ledger", case_name=case, winning_accounts=1, added_personal_spaces=1, owner_count=1)


def close_while_registering(url, db, emit, owner, owner_form):
    number, body = invitation(emit, owner, credentials("shared-browser"))
    with client(url) as tab, ThreadPoolExecutor(2) as pool:
        tab.cookies.update(owner.cookies)
        with db.transaction():
            hold_invitations(db, {number})
            signup = pool.submit(tab.post, "auth/register", json=body)
            wait_for_blocked(db, 1)
            closure = pool.submit(owner.patch, "auth/registration", json={"mode": "closed"})
            wait_for_blocked(db, 2)
        assert outcome(emit, "shared_browser_register", signup.result()) == (201, None)
        assert outcome(emit, "shared_browser_close", closure.result()) == (401, "unauthenticated")
        assert request(emit, tab, "me", 200)["role"] == "member"

    request(emit, owner, "login", 200, owner_form)
    unused_id, unused = invitation(emit, owner, credentials("unused-invitation"))
    before = counts(db)
    with client(url) as guest, ThreadPoolExecutor(2) as pool:
        with db.transaction():
            db.execute("""
                SELECT 1 FROM login_session s JOIN principal p USING (org_id,principal_id)
                WHERE p.is_owner FOR UPDATE OF s
            """).fetchall()
            closure = pool.submit(owner.patch, "auth/registration", json={"mode": "closed"})
            wait_for_blocked(db, 1)
            signup = pool.submit(guest.post, "auth/register", json=unused)
            wait_for_blocked(db, 2)
        closed = closure.result()
        assert outcome(emit, "policy_first_close", closed) == (200, None)
        assert closed.json() == {"mode": "closed"}
        assert outcome(emit, "policy_first_register", signup.result()) == (403, "registration_closed")
        assert counts(db) == before
        assert db.execute("""
            SELECT redeemed_by,redeemed_at FROM registration_invitation WHERE invitation_id=%s
        """, (unused_id,)).fetchone() == (None, None)
        member_form = {key: body[key] for key in ("email", "password")}
        assert request(emit, guest, "login", 200, member_form)["role"] == "member"


def verify():
    with environment("independent-races-" + uuid4().hex[:8]) as (url, db, key, emit):
        with client(url) as owner:
            form = credentials("owner")
            result = request(emit, owner, "setup", 201, form | {"setup_key": key})
            personal = next(w["workspace_id"] for w in result["workspaces"] if w["kind"] == "personal")
            request(emit, owner, "registration", 200, {"mode": "invite_only"})
            compete(url, db, emit, owner, personal, same_token=True)
            compete(url, db, emit, owner, personal, same_token=False)
            close_while_registering(url, db, emit, owner, form)


if __name__ == "__main__":
    verify()
