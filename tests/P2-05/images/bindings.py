"""Read the verified image capability through the same restricted roles as submission."""

import json
import os
import secrets
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [
    str(ROOT),
    str(ROOT / "tests/P1-18"),
    str(ROOT / "tests/P1-20/protocol"),
]
from cross_revocation import credentials, environment, lab, record
from peer import peer

from app.models.modalities import supports_images
from app.models.protocol import IMAGE_PROBE


def request(user, path, body=None, status=200, **headers):
    response = user.request(
        "POST" if body is not None else "GET", path, json=body, headers=headers
    )
    assert response.status_code == status, (
        path,
        response.status_code,
        response.headers.get("x-request-id"),
    )
    return response.json()


def publish_model(user, server, path, protocol, images):
    body = {
        "provider": "local-vllm",
        "model": server.model,
        "credential": server.secret,
        "protocol": protocol,
        "stream": True,
        "context_limit": server.context_limit,
    }
    server.book.clear()
    request(user, path, body | {"supports_images": True}, 422)
    model = request(user, path, body, 201)
    target = f"{path}/{model['id']}"
    revision = {"version": model["version"]}
    checked = request(user, target + "/verify", revision)
    assert checked["status"] == "verified" and checked["supports_images"] == images
    assert len(server.book) == 2 and all(
        (IMAGE_PROBE in str(m["body"])) == images for m in server.book
    )
    published = request(user, target + "/publish", revision)
    assert published["supports_images"] == images and published["status"] == "published"
    assert not any(
        secret in str(published) for secret in (server.base, server.secret, IMAGE_PROBE)
    )
    record("verified", protocol=protocol, images=images, posts=len(server.book))
    return {"id": model["id"], "origin": "personal", **revision}


def bind(user, model):
    body = {"name": "校对", "kind": "native", "model": model}
    draft = request(user, "agents", body, 201, **{"Idempotency-Key": uuid4().hex})
    target = "agents/" + draft["id"]
    tag = user.get(target + "/draft").raise_for_status().headers["etag"]
    request(user, target + "/releases", {"name": "初版"}, **{"If-Match": tag})
    (item,) = request(user, target + "/releases")["releases"]
    return draft["id"], int(item["resource_id"])


def current(db, user):
    session = request(user, "auth/me")
    return db.execute(
        "SELECT scope_id FROM membership WHERE principal_id=%s AND workspace_id=%s",
        (int(session["principal_id"]), int(session["workspace_id"])),
    ).fetchone()[0]


def main():
    with (
        environment() as (url, db, key),
        lab.client(url) as owner,
        lab.client(url) as member,
        peer() as service,
        patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32)),
        psycopg.connect(os.environ["TASK_DATABASE_URL"], autocommit=True) as tasks,
        psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as identity,
    ):

        def check(scope, resource, expected):
            for role in (tasks, identity):
                with role.transaction():
                    role.execute(
                        "SELECT set_config('app.scope_id',%s,true)", (str(scope),)
                    )
                    assert supports_images(role, scope, resource, 1) == expected
                    assert not supports_images(role, scope, resource, 2)
                    assert not supports_images(role, scope + 100, resource, 1)

        root = request(
            owner, "auth/setup", credentials("admin") | {"setup_key": key}, 201
        )
        request(member, "auth/register", credentials("user"), 201)
        personal = next(
            w["workspace_id"] for w in root["workspaces"] if w["kind"] == "personal"
        )
        public = next(
            w["workspace_id"] for w in root["workspaces"] if w["kind"] == "public"
        )
        request(member, "auth/workspace", {"workspace_id": public})
        request(owner, "auth/workspace", {"workspace_id": personal})
        author = current(db, owner)
        receiver = current(db, member)
        target = {"id": "local-vllm", "label": "回环", "base": service.base}
        os.environ["AET_MODEL_TARGETS"] = json.dumps([target])
        text = publish_model(owner, service, "models", "chat", False)
        _, plain = bind(owner, text)
        check(author, plain, False)
        configured = json.dumps([target | {"image_models": [service.model]}])
        os.environ["AET_MODEL_TARGETS"] = configured
        check(author, plain, False)
        visual = publish_model(owner, service, "models", "chat", True)
        agent, resource = bind(owner, visual)
        check(author, resource, True)
        check(receiver, resource, False)
        with patch.dict(
            os.environ,
            AET_MODEL_TARGETS=json.dumps([target | {"image_models": ["other"]}]),
        ):
            check(author, resource, False)
            assert not request(owner, "models/" + visual["id"])["supports_images"]
        spec = {"source_id": agent, "version": 1, "workspace_ids": [public]}
        preview = request(owner, "presets/preview", spec)
        grant = request(
            owner, "presets/apply", spec | {"fingerprint": preview["fingerprint"]}
        )
        (item,) = request(member, "presets")["items"]
        check(receiver, int(item["resource_id"]), True)
        request(owner, "presets/" + grant["grant_id"] + "/revoke", {})
        check(receiver, int(item["resource_id"]), False)
        request(
            owner, "models/" + visual["id"] + "/disable", {"version": visual["version"]}
        )
        check(author, resource, False)
        request(owner, "auth/workspace", {"workspace_id": public})
        space = publish_model(owner, service, "space-models", "responses", True)
        path = "space-models/" + space["id"]
        bound = request(member, path + "/bind", {"version": space["version"]})
        check(receiver, int(bound["resource_id"]), True)
        request(owner, path + "/disable", {"version": space["version"]})
        check(receiver, int(bound["resource_id"]), False)
        record(
            "PASS",
            verified=True,
            legacy_unchanged=True,
            scopes=["personal", "distributed", "shared"],
            stale_version=False,
            disabled=False,
            withdrawn=False,
            roles=["tasks", "identity"],
        )


if __name__ == "__main__":
    main()
