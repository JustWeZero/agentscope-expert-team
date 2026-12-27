"""X05. Use the installed API, its unprivileged role and the trusted tool entry."""

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg

from measure import lab, setup
from app import preferences
from app.identity import Rejected
from app.storage import Scope

PROMPTS = "settings/prompts"


def request(client, method, path, status, data=None):
    result = client.request(method, path, json=data)
    assert result.status_code == status, (
        path,
        status,
        result.status_code,
        result.headers["x-request-id"],
    )
    return result.json() if result.content else None


def run(name):
    with (
        lab.environment(name) as (url, db, key, emit),
        lab.client(url) as owner,
        lab.client(url) as member,
        lab.client(url) as admin,
        psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as tool,
    ):
        person = setup(key, owner, member)
        staff = {"email": "staff@example.test", "role": "admin"}
        token = request(owner, "POST", "auth/invitations", 201, staff)["invite_token"]
        logged = request(
            admin,
            "POST",
            "auth/register",
            201,
            dict(person, email=staff["email"], invite_token=token),
        )
        scope = Scope(
            *db.execute(
                """SELECT scope_id,org_id,workspace_id,principal_id FROM membership
               WHERE workspace_id=%s AND principal_id=%s""",
                (logged["workspace_id"], logged["principal_id"]),
            ).fetchone()
        )
        assert request(member, "GET", "settings", 200) == {
            "send_mode": "enter",
            "manage_presets": False,
            "prompts": [],
        }
        request(member, "PATCH", "settings", 200, {"send_mode": "ctrl_enter"})
        request(
            member,
            "PATCH",
            "settings",
            422,
            {"send_mode": "enter", "principal_id": "1"},
        )
        secret = uuid4().hex
        private = {"name": "提取要点", "body": secret, "scope": "personal"}
        personal = request(member, "POST", PROMPTS, 201, private)
        path = PROMPTS + "/" + personal["prompt_id"]
        request(member, "POST", PROMPTS, 409, private)
        request(member, "POST", PROMPTS, 422, dict(private, owner_id="1"))
        edit = {"name": "整理", "body": "列出材料中的主要事实。"}
        for peer in (owner, admin):
            view = request(peer, "GET", "settings", 200)
            assert view == {"send_mode": "enter", "manage_presets": True, "prompts": []}
            request(peer, "PATCH", path, 404, edit)
            request(peer, "DELETE", path, 404)
        preset = dict(edit, scope="preset")
        request(member, "POST", PROMPTS, 403, preset)
        shared = request(admin, "POST", PROMPTS, 201, preset)
        item = PROMPTS + "/" + shared["prompt_id"]
        assert request(member, "GET", "settings", 200) == {
            "send_mode": "ctrl_enter",
            "manage_presets": False,
            "prompts": [personal, shared],
        }
        request(member, "DELETE", item, 403)
        change = preferences.Prompt(**edit)
        target = int(shared["prompt_id"])
        assert preferences.tool_write(tool, scope, change, target) == shared
        emit("isolation", owner_and_admin="404", forged_owner=422, preset_delete=403)

        with ThreadPoolExecutor(max_workers=1) as workers:
            with db.transaction():
                db.execute(
                    "UPDATE principal SET is_admin=false WHERE principal_id=%s",
                    (scope.principal_id,),
                )
                pending = workers.submit(
                    request, admin, "PATCH", item, 403, dict(edit, body=secret)
                )
                deadline = time.monotonic() + 10
                while not db.execute("""SELECT EXISTS(SELECT FROM pg_stat_activity
                    WHERE usename='aet_identity' AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))""").fetchone()[
                    0
                ]:
                    assert not pending.done() and time.monotonic() < deadline
                    db.execute("SELECT pg_stat_clear_snapshot()")
                    time.sleep(0.02)
            assert pending.result()["error"]["code"] == "preset_forbidden"
        request(admin, "DELETE", item, 403)
        request(admin, "PATCH", "auth/registration", 403, {"mode": "closed"})
        try:
            preferences.tool_write(tool, scope, change, target)
        except Rejected as error:
            assert (error.status, error.code) == (403, "preset_forbidden")
        else:
            raise AssertionError("stale tool permission")
        saved = preferences.tool_write(
            tool, scope, preferences.Preferences(send_mode="ctrl_enter")
        )
        assert saved["send_mode"] == "ctrl_enter"
        assert request(admin, "GET", "settings", 200) == {
            "send_mode": "ctrl_enter",
            "manage_presets": False,
            "prompts": [shared],
        }
        assert db.execute(
            "SELECT body,version FROM prompt_template WHERE prompt_id=%s", (target,)
        ).fetchone() == (edit["body"], 2)
        assert request(owner, "GET", "auth/registration", 200)["mode"] == "open"
        request(member, "PATCH", path, 200, edit)
        request(member, "DELETE", path, 204)
        request(owner, "DELETE", item, 204)
        assert not request(member, "GET", "settings", 200)["prompts"]
        rows = db.execute(
            "SELECT to_jsonb(e) FROM management_event e ORDER BY event_id"
        ).fetchall()
        assert not any(
            value in json.dumps(rows)
            for value in [secret, token, person["password"], staff["email"]]
        )
        denied = [
            (row["channel"], row["operation"])
            for (row,) in rows
            if row["scope_id"] == scope.scope_id and row["outcome"] == "denied"
        ]
        assert denied == [
            ("api", "prompt.update"),
            ("api", "prompt.delete"),
            ("tool", "prompt.update"),
        ]
        assert tool.execute("SELECT count(*) FROM account_preference").fetchone() == (
            0,
        )
        emit(
            "demotion",
            denied=denied,
            preset_version=2,
            unauthorized_writes=0,
            personal="ctrl_enter",
            audit_rows=len(rows),
            sensitive_values=0,
        )


if __name__ == "__main__":
    run(sys.argv[1])
