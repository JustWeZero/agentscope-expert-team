"""Create real public-space workloads through the reverse proxy."""

import json
import sys
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import httpx
from cluster import BASE, PEER, ROOT, SITE, TLS, record, sql, wait_for

sys.path.insert(0, str(ROOT / "tests/P4-02"))
from connections import publish


def api():
    user = httpx.Client(
        base_url=BASE + "api/v1/",
        timeout=90,
        trust_env=False,
        headers={"X-Requested-With": "aet-web"},
    )
    account = {
        "email": "release@example.test",
        "password": (SITE / "password").read_text(),
    }
    if call(user, "system/info")["setup_state"] == "required":
        call(
            user,
            "auth/setup",
            dict(account, setup_key=(SITE / "secrets/setup_key").read_text()),
            201,
        )
    else:
        call(user, "auth/login", account)
    return user


def call(user, path, body=None, expected=200, *, key=None, tag=None):
    headers = {"Idempotency-Key": key or uuid4().hex} if body is not None else {}
    if tag:
        headers["If-Match"] = tag
    result = user.request(
        "POST" if body is not None else "GET", path, json=body, headers=headers
    )
    if result.status_code != expected:
        raise AssertionError(
            (
                path,
                expected,
                result.status_code,
                result.headers.get("x-request-id"),
                result.json().get("error", {}).get("code"),
            )
        )
    return result.json() if expected != 204 else None


def model(user):
    draft = {
        "provider": "lab",
        "credential": (PEER / "model_token").read_text(),
        "model": "team/fixed:7b",
        "protocol": "chat",
        "context_limit": 8192,
        "max_output_tokens": 512,
        "temperature": 0,
    }
    for expired in (True, False):
        entry = call(user, "space-models", draft, 201)
        path = "space-models/" + entry["id"]
        version = {"version": entry["version"]}
        marker = PEER / "expire"
        if expired:
            marker.touch()
        try:
            status = call(user, path + "/verify", version)["status"]
        finally:
            marker.unlink(missing_ok=True)
        record("certificate", expired=expired, status=status)
        if expired:
            assert status in ("failed", "unknown")
            call(user, path + "/publish", version, 409)
        else:
            assert status == "verified"
            call(user, path + "/publish", version)
            return dict(origin="shared", id=entry["id"], **version)


def definition(user, model_ref, name, **extra):
    item = call(
        user,
        "agents",
        dict(
            kind="native",
            name=name,
            instructions="只按授权执行。",
            model=model_ref,
            **extra,
        ),
        201,
    )
    path = "agents/" + item["id"]
    draft = user.get(path + "/draft").raise_for_status()
    call(user, path + "/releases", {"name": "第一版"}, tag=draft.headers["etag"])
    revision = call(user, path + "/draft")["revision"]
    release = call(user, path + "/releases")["releases"][0]
    return {
        "agent_id": item["id"],
        "revision": revision,
        "target": {
            "resource_id": release["resource_id"],
            "version": release["version"],
            "mode": "mention",
        },
    }


def command(user, definition, message):
    target = definition["target"]
    preview = call(user, "chat/preview", target)
    return dict(
        target, command="submit", message=message, fingerprint=preview["fingerprint"]
    )


def setup(user):
    # Any matching slot may run these workloads. No production spaces are connected.
    sql("UPDATE queue_policy SET pool_id=NULL WHERE isolation='sandbox'")
    connection = publish(
        user,
        SimpleNamespace(url=TLS, token=(PEER / "mcp_token").read_text()),
        mode="jobs",
    )
    model_ref = model(user)
    slow = definition(user, model_ref, "慢速确认")
    pending = definition(
        user,
        model_ref,
        "调拨确认",
        job_connection=connection,
        tools=[{"name": t} for t in ("start_job", "read_job", "ask_user")],
    )
    (SITE / "definitions").write_text(
        json.dumps({"slow": slow, "pending": pending, "model": model_ref})
    )
    record(
        "definitions", model_version=model_ref["version"], connection=connection["id"]
    )


def park(user):
    defs = json.loads((SITE / "definitions").read_text())
    body = command(user, defs["pending"], "只调拨一次，询问用户区域。")
    root = call(user, "tasks", body)["root_id"]
    path = "tasks/" + root

    def pending():
        snap = call(user, path)
        if snap["state"] in ("done", "failed", "cancelled"):
            raise AssertionError((snap["state"], snap.get("failure")))
        return call(user, "questions")["questions"]

    (question,) = wait_for(pending)
    assert question["root_id"] == root
    (SITE / "question").write_text(json.dumps(question))
    record("parked", root=root, job=sql("SELECT state FROM external_job"))


if __name__ == "__main__":
    with closing(api()) as user:
        setup(user)
        park(user)
