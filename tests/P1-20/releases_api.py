"""X06. Exercise model publication and use through real, scoped database roles."""

import json
import os
import secrets
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import psycopg

HERE = Path(__file__).resolve().parent
sys.path[:0] = [
    str(HERE.parents[1]),
    str(HERE / "protocol"),
    str(HERE.parent / "P1-16"),
]
import lab
from peer import peer

from app import identity
from app.api import COOKIE
from app.models import releases
from contracts.models import Blocked

lab.OUT = HERE / ".runtime"


def exercise(name, service, live):
    target = dict(id="local-vllm", label="本机验证", base=service.base)
    verify = releases.verify

    async def record(gateway, route, **kwargs):
        gateway.audit = lambda *args: emit(
            "upstream", protocol=route.protocol, trace=args
        )
        try:
            checked = await verify(gateway, route, **kwargs)
        except Blocked as exc:
            emit("refused", protocol=route.protocol, code=exc.code)
            raise
        emit("feedback", **checked)
        return checked

    with (
        patch.dict(
            os.environ,
            AET_MASTER_KEY=secrets.token_hex(32),
            AET_MODEL_TARGETS=json.dumps([target]),
        ),
        lab.environment(name) as (url, db, key, emit),
        patch.object(releases, "verify", record),
        lab.client(url) as owner,
        lab.client(url) as other,
        psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as client,
    ):

        def call(who, path, data=None, status=200):
            response = who.request(
                "GET" if data is None else "POST", path, json=data, timeout=165
            )
            assert (
                service.secret not in response.text
                and service.base not in response.text
            )
            assert response.status_code == status, (
                path,
                status,
                response.status_code,
                response.headers.get("x-request-id"),
            )
            return response.json()

        def switch(who, user, idx):
            return call(
                who,
                "auth/workspace",
                {"workspace_id": user["workspaces"][idx]["workspace_id"]},
            )

        def bind(who, row, expect):
            with client.transaction():
                user = identity.authenticate(client, who.cookies[COOKIE])
                try:
                    releases.require_personal(client, user)
                    gateway, route = releases.published(
                        client, user.scope, int(row["id"]), row["version"]
                    )
                except identity.Rejected as e:
                    assert e.status == expect
                except Blocked as e:
                    assert e.code == expect
                else:
                    assert (
                        expect == "ok"
                        and route.scope == user.scope
                        and route.model == service.model
                    )

        account = dict(
            email="owner@example.test", password="Local2" + secrets.token_hex(10)
        )
        user = call(owner, "auth/setup", dict(account, setup_key=key), 201)
        member = call(
            other, "auth/register", dict(account, email="other@example.test"), 201
        )
        access = dict(provider=target["id"], credential=service.secret)
        call(owner, "models", status=403)
        call(owner, "models/discover", access, 403)
        switch(owner, user, 1)
        switch(other, member, 1)
        assert call(owner, "models")["models"] == []
        call(owner, "models/discover", dict(access, base="http://example.test"), 422)
        call(owner, "models/discover", dict(access, provider="unapproved"), 409)
        assert service.model in call(owner, "models/discover", access)["models"]
        draft = dict(
            access,
            model=service.model,
            context_limit=2048,
            max_output_tokens=384,
            temperature=0.0,
            stream=True,
        )
        call(owner, "models", dict(draft, protocol="chat", scope_id=1), 422)
        for i, protocol in enumerate(("chat", "responses"), 1):
            row = call(owner, "models", dict(draft, protocol=protocol), 201)
            assert row["status"] == "draft" and row["version"] == i
            revision = {"version": i}
            item = "models/" + row["id"]
            call(owner, item + "/publish", revision, 409)
            call(owner, item + "/verify", {"version": i + 1}, 409)
            call(other, item, status=404)
            call(other, item + "/verify", revision, 404)
            check = call(owner, item + "/verify", revision)
            call(owner, item + "/verify", revision, 409)
            report, sealed = db.execute(
                "SELECT report,sealed FROM model_release WHERE id=%s", (row["id"],)
            ).fetchone()
            assert service.secret.encode() not in sealed
            emit(
                "probe",
                protocol=protocol,
                live=live,
                status=check["status"],
                report=report,
            )
            if check["status"] != "verified" and live:
                continue
            assert (
                check["status"] == "verified" and len(set(report["request_ids"])) == 2
            )
            assert call(owner, item + "/publish", revision)["status"] == "published"
            bind(owner, row, "ok")
            bind(other, row, 404)
            switch(owner, user, 0)
            call(owner, item, status=403)
            call(owner, item + "/verify", revision, 403)
            bind(owner, row, 403)
            switch(owner, user, 1)
            assert call(owner, item + "/disable", revision)["status"] == "disabled"
            bind(owner, row, "model_disabled")
        if not live:
            assert len(service.book) == 4
            service.secret = secrets.token_hex(24)
            twin = call(
                other,
                "models",
                dict(draft, credential=service.secret, protocol="chat"),
                201,
            )
            assert twin["version"] == 1 and call(other, "models")["models"] == [twin]
            assert (
                call(other, "models/" + twin["id"] + "/verify", {"version": 1})[
                    "status"
                ]
                == "verified"
            )
            call(owner, "models/" + twin["id"], status=404)
            service.scenario = "missing"
            bad = call(
                other,
                "models",
                dict(draft, credential=service.secret, protocol="responses"),
                201,
            )
            path = "models/" + bad["id"]
            assert call(other, path + "/verify", {"version": 2})["status"] == "failed"
            call(other, path + "/verify", {"version": 2}, 409)
            assert len(service.book) == 7
            emit(
                "isolation",
                personal=404,
                public=403,
                disabled="rejected",
                posts=len(service.book),
                retries=0,
            )


if __name__ == "__main__":
    if "--live" in sys.argv:
        exercise(
            sys.argv[1],
            SimpleNamespace(
                base="http://127.0.0.1:" + os.environ["AET_TEST_VLLM_PORT"] + "/v1",
                secret=Path(os.environ["AET_TEST_VLLM_KEY_FILE"]).read_text().strip(),
                model="Qwen3.5-9B",
            ),
            True,
        )
    else:
        with peer() as local:
            local.context_limit = 2048
            exercise(sys.argv[1], local, False)
