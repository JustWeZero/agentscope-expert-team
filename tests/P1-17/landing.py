"""X02. Replay a signup and logins against the production identity role."""

import secrets
import sys
from concurrent.futures import ThreadPoolExecutor

from support import call, client, environment


def check(name):
    with (
        environment(name) as (url, db, key, emit),
        client(url) as owner,
        client(url) as member,
    ):
        password = "Check2" + secrets.token_hex(8)
        owner_info = call(owner, "auth/setup", {
            "email": "owner@example.test", "password": password, "setup_key": key,
        }, 201)
        public = owner_info["workspace_id"]
        assert owner_info["managed_workspace_ids"] == [public]
        credentials = {"email": "member@example.test", "password": password}
        with ThreadPoolExecutor(3) as pool:
            def register(_):
                with client(url) as peer:
                    return peer.post("auth/register", json=credentials)
            attempts = list(pool.map(register, range(3)))
        statuses = sorted(reply.status_code for reply in attempts)
        assert statuses == [201, 409, 409]
        user = next(reply.json() for reply in attempts if reply.status_code == 201)
        assert user["workspace_id"] == public and not user["managed_workspace_ids"]
        assert owner_info["workspaces"][0] == user["workspaces"][0]
        person = user["principal_id"]
        personal = user["workspaces"][1]["workspace_id"]
        other = owner_info["workspaces"][1]["workspace_id"]
        assert personal != other
        emit("signup_race", attempts=statuses, public=public, personal=[other, personal])

        def login(expected, link=None):
            body = credentials | ({"workspace_id": link} if link else {})
            context = call(member, "auth/login", body)
            assert context["workspace_id"] == expected, (context["workspace_id"], expected)
            assert all(s["workspace_id"] != other for s in context["workspaces"])
            emit("landing", link=link, expected=expected, actual=context["workspace_id"])

        login(public)
        login(personal, personal)
        login(personal, other)
        login(personal)
        shared = str(db.execute(
            "INSERT INTO workspace(org_id,kind) VALUES (1,'shared') RETURNING workspace_id"
        ).fetchone()[0])
        db.execute(
            "INSERT INTO membership(org_id,workspace_id,principal_id,is_admin) VALUES (1,%s,%s,true)",
            (shared, owner_info["principal_id"]),
        )
        db.execute(
            """INSERT INTO space_invitation(org_id,workspace_id,principal_id,issued_by)
               VALUES (1,%s,%s,%s)""",
            (shared, person, owner_info["principal_id"]),
        )
        call(member, "auth/login", credentials | {"password": password + "x"}, 401)
        login(shared, public)
        assert db.execute("SELECT count(*) FROM space_invitation").fetchone() == (0,)
        login(shared)
        login(personal, personal)
        db.execute("UPDATE membership SET enabled=false WHERE workspace_id=%s AND principal_id=%s",
                   (shared, person))
        db.execute(
            """INSERT INTO space_invitation(org_id,workspace_id,principal_id,issued_by,expires_at)
               VALUES (1,%s,%s,%s,now() - interval '1 second')""",
            (shared, person, owner_info["principal_id"]),
        )
        login(personal, shared)
        call(member, "auth/workspace", {"workspace_id": shared}, 403, code="forbidden")
        db.execute("UPDATE membership SET enabled=false WHERE workspace_id=%s", (personal,))
        login(public, shared)
        call(member, "auth/register", credentials, 409, code="account_exists")
        counts = db.execute(
            """SELECT count(*),count(DISTINCT personal_owner) FROM workspace WHERE kind='personal'"""
        ).fetchone()
        assert counts == (2, 2)
        emit("replay", personal=counts[0], accounts=counts[1], extra_personal=0, external_calls=0)


if __name__ == "__main__":
    check(sys.argv[1])
