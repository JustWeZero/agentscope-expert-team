"""Independent PostgreSQL/API checks for instance selection and queued controls."""

import json
import os
import runpy
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg

from app.catalog.presets import publish
from app.models.broker import Broker, Connection
from app.storage import Scope
from app.storage.migrate import migrate

ROOT = Path(__file__).resolve().parents[3]
API = runpy.run_path(str(ROOT / "tests/P2-01/api/drafts.py"))
BASE = "/api/v1"
SCOPE = Scope(1, 1, 1, 1)


@contextmanager
def fixture():
    cluster = runpy.run_path(str(ROOT / "tests/P1-06/cluster.py"))["cluster"]
    with cluster() as dsn, psycopg.connect(dsn, autocommit=True) as owner:
        assert "0043_instances_and_attempts.sql" in migrate(owner) and not migrate(
            owner
        )
        identity = API["login_role"](owner, dsn, "identity")
        tasks = API["login_role"](owner, dsn, "tasks")
        env = {
            "DATABASE_URL": identity,
            "TASK_DATABASE_URL": tasks,
            "ALLOW_KEYLESS_SETUP": "1",
            "SETUP_KEY": "",
            "TASK_ADMISSION_OPEN": "1",
        }
        with (
            patch.dict(os.environ, env),
            API["client"]() as browser,
            API["client"]() as other,
        ):
            expect(
                browser.post(
                    f"{BASE}/auth/setup", json=API["credentials"]("instance-owner")
                ),
                201,
            )
            expect(
                other.post(
                    f"{BASE}/auth/register", json=API["credentials"]("instance-member")
                ),
                201,
            )
            owner.execute("INSERT INTO queue_policy VALUES(1,1,true,20,2,'sandbox')")
            owner.execute(
                """INSERT INTO executor VALUES(gen_random_uuid(),sha256('instance-fixture'),1,'direct','sandbox',
                       clock_timestamp()+interval '5 minutes',gen_random_uuid(),gen_random_uuid(),true)"""
            )
            yield dsn, owner, browser, other


def expect(response, status=200, code=None):
    assert response.status_code == status, (
        response.request.url.path,
        response.status_code,
        response.text,
    )
    if code:
        assert response.json()["error"]["code"] == code, response.text
    return response.json()


def key(value=None):
    return {"Idempotency-Key": value or uuid4().hex}


def submit(
    browser,
    expert,
    *,
    conversation=None,
    instance=None,
    message="目标",
    target_extra=None,
):
    target = {
        "resource_id": str(expert.resource_id),
        "version": expert.version,
        "mode": "chat",
    }
    if conversation is not None:
        target["conversation_id"] = conversation
    if instance is not None:
        target["instance"] = instance
    if target_extra:
        target.update(target_extra)
    preview = expect(browser.post(f"{BASE}/chat/preview", json=target))
    return browser.post(
        f"{BASE}/tasks",
        json={
            **target,
            "command": "submit",
            "message": message,
            "fingerprint": preview["fingerprint"],
        },
        headers=key(),
    )


def action(snapshot, kind):
    return next(item for item in snapshot["allowed_actions"] if item["command"] == kind)


def snapshot(browser, root):
    return expect(browser.get(f"{BASE}/tasks/{root}"))


def controls(browser, other, expert):
    first = expect(submit(browser, expert))
    root, conversation = first["root_id"], first["conversation_id"]
    path = f"{BASE}/tasks/{root}"
    active = snapshot(browser, root)
    instance = active["instance_id"]
    assert instance and [i["command"] for i in active["allowed_actions"]] == [
        "cancel",
        "revise",
        "guide",
        "follow_up",
    ]
    second = expect(
        submit(browser, expert, conversation=conversation, instance={"mode": "new"})
    )
    other_instance = snapshot(browser, second["root_id"])["instance_id"]
    assert other_instance != instance
    expected = {str(instance), str(other_instance)}
    listing = f"{BASE}/conversations/{conversation}/instances"
    params = {"resource_id": str(expert.resource_id), "version": expert.version}
    assert {
        item["id"] for item in expect(browser.get(listing, params=params))["items"]
    } == expected
    expect(other.get(listing, params=params), 404, "not_found")
    expect(
        submit(
            browser,
            expert,
            conversation=conversation,
            instance={"mode": "reuse", "id": instance},
        ),
        409,
        "instance_busy",
    )
    expect(
        submit(
            browser,
            expert,
            conversation=conversation,
            instance={"mode": "reuse", "id": "999999"},
        ),
        409,
        "instance_unavailable",
    )

    replay_key = uuid4().hex
    guidance = {**action(active, "guide"), "message": "按万元呈现"}
    queued = expect(
        browser.post(path + "/guides", json=guidance, headers=key(replay_key))
    )
    assert queued["state"] == "queued" and queued["message"] == guidance["message"]
    assert (
        expect(
            browser.get(
                f"{BASE}/task-receipts",
                params={"command": "guide"},
                headers=key(replay_key),
            )
        )
        == queued
    )
    expect(
        other.get(
            f"{BASE}/task-receipts",
            params={"command": "guide"},
            headers=key(replay_key),
        ),
        404,
        "not_found",
    )
    expect(
        browser.post(
            path + "/guides",
            json={**guidance, "message": "换个目标"},
            headers=key(replay_key),
        ),
        409,
        "idempotency_conflict",
    )
    expect(
        browser.post(
            path + "/follow-ups",
            json={**action(active, "follow_up"), "message": "再比较去年"},
            headers=key(),
        )
    )
    assert "follow_up" not in {
        item["command"] for item in snapshot(browser, root)["allowed_actions"]
    }

    changed = expect(
        browser.post(
            path + "/revise",
            json={**action(active, "revise"), "message": "修改后的目标"},
            headers=key(),
        )
    )
    assert changed["root_id"] == root
    revised = snapshot(browser, root)
    assert (
        revised["instance_id"] == instance
        and revised["revision_no"] == 2
        and revised["task"]["attempt_no"] == 1
    )
    assert revised["task"]["task_id"] != active["task"]["task_id"] and int(
        revised["stop_epoch"]
    ) > int(active["stop_epoch"])
    assert [entry["state"] for entry in revised["inputs"]] == ["discarded", "discarded"]
    assert [(item["revision_no"], item["state"]) for item in revised["attempts"]] == [
        (1, "cancelled"),
        (2, "ready"),
    ]
    expect(
        browser.post(path + "/cancel", json=action(active, "cancel"), headers=key()),
        409,
        "stale_action",
    )
    expect(
        browser.post(path + "/cancel", json=action(revised, "cancel"), headers=key())
    )
    reused = expect(
        submit(
            browser,
            expert,
            conversation=conversation,
            instance={"mode": "reuse", "id": instance},
        )
    )
    assert (
        reused["root_id"] != root
        and snapshot(browser, reused["root_id"])["instance_id"] == instance
    )
    assert snapshot(browser, second["root_id"])["state"] == "active"
    names = [item["kind"] for item in expect(browser.get(path + "/events"))["events"]]
    assert names.count("input.queued") == 2 and names.count("input.discarded") == 2
    print(
        json.dumps(
            {
                "case": "controls",
                "same_conversation_distinct_instances": True,
                "revision_preserved_root": True,
                "input_receipt_recovered": True,
                "stale_cancel_denied": True,
                "reuse_after_cancel": True,
            }
        ),
        flush=True,
    )


def main():
    assert __debug__
    with fixture() as (_, owner, browser, other):
        route = Connection(SCOPE, uuid4(), "fixture", "local-test", "deterministic")
        expert = publish(
            owner,
            SCOPE,
            Broker("deterministic", [(route, None)]),
            route,
            context_limit=8192,
        )
        controls(browser, other, expert)
    print('{"case":"summary","status":"PASS"}', flush=True)


if __name__ == "__main__":
    main()
