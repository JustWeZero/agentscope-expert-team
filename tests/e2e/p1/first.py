"""Start from an empty database and check a new member's preset and takeover fence."""

import asyncio
import json
import os
import secrets
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from pydantic import SecretStr

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "P1-25"))
from onsite import Handler, lab, peer, runner_role
from driver import Objects, drive
from auth import credentials
from app.catalog import presets, space_models
from app.models import releases
from app.models.broker import Connection
from app.runner import execute
from app.scheduler import queue
from app.storage import Scope

lab.OUT = HERE / ".runtime"


def exercise(name, service, live):
    config = [
        service.target
        if live
        else dict(id="local-vllm", label="本地验证", base=service.base)
    ]
    with (
        patch.dict(
            os.environ,
            AET_MASTER_KEY=secrets.token_hex(32),
            AET_MODEL_TARGETS=json.dumps(config),
            TASK_ADMISSION_OPEN="1",
        ),
        lab.environment(name) as (url, db, setup, emit),
        runner_role(db) as worker,
        lab.client(url) as admin,
        lab.client(url) as guest,
        lab.client(url) as fresh,
    ):

        def request(client, path, data=None, status=200, *, key=None):
            res = client.request(
                "GET" if data is None else "POST",
                path,
                json=data,
                timeout=180,
                headers={"Idempotency-Key": key} if key else {},
            )
            assert res.status_code == status, (
                path,
                res.status_code,
                res.headers.get("x-request-id"),
            )
            assert service.secret not in res.text and service.base not in res.text
            return res.json()

        owner = request(
            admin, "auth/setup", dict(credentials("owner"), setup_key=setup), 201
        )
        user = credentials("newbie")
        invite = request(
            admin, "auth/invitations", dict(email=user["email"], role="member"), 201
        )
        member = request(
            guest, "auth/register", dict(user, invite_token=invite["invite_token"]), 201
        )
        assert (
            request(fresh, "auth/login", user)["principal_id"] == member["principal_id"]
        )
        public = owner["workspace_id"]
        assert member["workspace_id"] == public

        def scope(info):
            return Scope(
                *db.execute(
                    """SELECT scope_id,org_id,workspace_id,principal_id FROM membership
                WHERE workspace_id=%s AND principal_id=%s AND enabled""",
                    (public, info["principal_id"]),
                ).fetchone()
            )

        db.execute(
            "INSERT INTO queue_policy VALUES(1,%s,true,20,20,'sandbox')", (public,)
        )
        primary, replacement = uuid4(), uuid4()
        for holder in (primary, replacement):
            db.execute(
                """INSERT INTO executor VALUES (%s,sha256(%s),1,'direct','sandbox',
                clock_timestamp()+interval '10 minutes',gen_random_uuid(),gen_random_uuid(),true)""",
                (holder, secrets.token_bytes(32)),
            )

        route = Connection(
            scope(member),
            uuid4(),
            config[0]["id"],
            service.model,
            "live",
            service.base + "/chat/completions",
            uuid4(),
            temperature=0,
            max_output_tokens=384,
        )
        gateway = releases.provider(route.provider, service.base).gateway(
            route, SecretStr(service.secret)
        )
        preset = presets.publish(
            db, scope(owner), gateway.broker, route, context_limit=2048
        )
        target = dict(resource_id=str(preset.resource_id), version=preset.version)
        assert [
            x["resource_id"] for x in request(guest, "conversations")["experts"]
        ] == [target["resource_id"]]
        assert not request(admin, "conversations")["experts"]

        def submit(binding):
            selection = dict(binding, mode="chat")
            review = request(guest, "chat/preview", selection)
            assert review["model_services"] and "message" in review["external_fields"]
            return request(
                guest,
                "tasks",
                dict(selection, command="submit", message="只回答整数。三加四等于几？",
                     fingerprint=review["fingerprint"]),
                key=uuid4().hex,
            )

        def start(holder, receipt, seconds):
            offer = queue.scan(worker, holder)
            assert offer and offer.message.root_id == receipt["root_id"]
            ticket = queue.claim(worker, holder, offer, timedelta(seconds=seconds))
            assert ticket and queue.apply(worker, holder, ticket, "start")
            return ticket

        if not live:
            service.scenario = "plain"
        receipt = submit(target)
        ticket = start(primary, receipt, 120)
        drive(worker, primary, ticket, gateway)
        path = "tasks/" + receipt["root_id"]
        snap = request(guest, path)
        assert snap["state"] == "done" and "7" in snap["answer"]
        assert request(fresh, path)["answer"] == snap["answer"]
        request(admin, path, status=404)
        ledger = db.execute(
            "SELECT provider_request_id,generation_id,first_ms,outcome FROM model_call"
        ).fetchall()
        assert len(ledger) == 1 and ledger[0][-1] == "completed"
        emit(
            "invited",
            live=live,
            ledger=ledger,
            root=receipt["root_id"],
            refreshed=True,
            cross_read=404,
        )

        cancel_path = "tasks/" + submit(target)["root_id"]
        (action,) = [a for a in request(fresh, cancel_path)["allowed_actions"] if a["command"] == "cancel"]
        key = uuid4().hex
        cancelled = request(fresh, cancel_path + "/cancel", action, key=key)
        assert request(guest, cancel_path + "/cancel", action, key=key) == cancelled
        assert request(guest, cancel_path)["state"] == "cancelled"
        assert queue.scan(worker, primary) is None
        emit("cancelled", replay=True, model_requests=0)

        if not live:
            service.scenario = "ok"

        def publish_model(version):
            draft = request(
                admin,
                "space-models",
                dict(
                    provider=config[0]["id"],
                    credential=service.secret,
                    model=service.model,
                    protocol="chat",
                    context_limit=2048,
                    max_output_tokens=384,
                    temperature=0,
                ),
                201,
            )
            model = "space-models/" + draft["id"]
            assert draft["version"] == version
            for operation, expected in (
                ("verify", "verified"),
                ("publish", "published"),
            ):
                assert (
                    request(admin, model + "/" + operation, dict(version=version))[
                        "status"
                    ]
                    == expected
                )
            return model

        first, second = publish_model(1), publish_model(2)
        receipt = submit(request(guest, first + "/bind", dict(version=1)))
        stale = start(primary, receipt, 3)
        with queue.execution(worker, primary, stale) as active:
            cached = space_models.for_execution(
                worker, active, stale.offer.message, gateway
            )
        count = (
            db.execute("SELECT count(*) FROM model_call").fetchone()
            if live
            else len(service.book)
        )
        assert (
            request(admin, first + "/disable", dict(version=1))["status"] == "disabled"
        )
        assert request(guest, second)["status"] == "published"
        db.execute(
            "SELECT pg_sleep(greatest(0,extract(epoch FROM due-clock_timestamp()))) FROM task WHERE root_id=%s",
            (receipt["root_id"],),
        )
        assert not queue.apply(worker, primary, stale, "renew")
        new = start(replacement, receipt, 60)
        assert int(new.offer.lease_epoch) == int(stale.offer.lease_epoch) + 1
        assert not queue.apply(worker, primary, stale, "finish")
        result = asyncio.run(
            execute(SimpleNamespace(holder=replacement), worker, cached, Objects(), new)
        )
        assert result == "authorization_changed", result
        if live:
            assert db.execute("SELECT count(*) FROM model_call").fetchone() == count
        else:
            assert len(service.book) == count
        assert db.execute("SELECT count(*) FROM model_call").fetchone() == (1,)
        assert db.execute(
            """SELECT count(*),count(*) FILTER(WHERE t.root_id=%s)
               FROM expert_output o JOIN event e USING(scope_id,task_id,attempt_no,event_id)
               JOIN task t ON (t.scope_id,t.task_id)=(o.scope_id,o.task_id)
               WHERE e.kind='task.done'""",
            (receipt["root_id"],),
        ).fetchone() == (1, 0)
        assert not request(guest, "tasks/" + receipt["root_id"])["answer"]
        emit(
            "disabled_before_takeover",
            epoch=new.offer.lease_epoch,
            reason=result,
            alternate_version=2,
            new_model_requests=0,
            stale_finish=False,
        )


if __name__ == "__main__":
    assert __debug__
    if "--live" in sys.argv:
        from deploy.dev.model import live_model

        exercise(sys.argv[1], live_model(), True)
    else:
        original = Handler.chat

        def chat(self, generation, text, call, stream):
            if self.server.scenario == "plain":
                text, call = "7", None
            return original(self, generation, text, call, stream)

        with peer() as service, patch.object(Handler, "chat", chat):
            service.context_limit = 2048
            exercise(sys.argv[1], service, False)
