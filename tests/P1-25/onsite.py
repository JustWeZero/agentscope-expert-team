"""G07 on localhost. Bind through Chromium and run a real guest turn for each member."""

import json
import os
import secrets
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
from playwright.sync_api import sync_playwright
from psycopg.conninfo import make_conninfo

from panel import publish, bind, disable
from statistics import median
from time import perf_counter

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [
    str(ROOT),
    str(HERE.parent / "P1-16"),
    str(HERE.parent / "P1-20/protocol"),
]
import lab
from driver import drive
from peer import Handler, peer
from app.models.broker import Broker
from app.models.gateway import Gateway
from app.scheduler import queue

lab.OUT = HERE / ".runtime"
BASE = "space-models"


def runner_role(db):
    db.execute("CREATE ROLE aet_scheduler")
    for grant in ("scheduler", "model", "checkpoint"):
        db.execute((ROOT / "db" / (grant + "_grants.sql")).read_text(encoding="utf8"))
    dsn = make_conninfo(**db.info.get_parameters(), password=db.info.password)
    return psycopg.connect(
        lab.role(db, dsn, "aet_runner", "runner_grants.sql"), autocommit=True
    )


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
        lab.client(url) as owner,
        lab.client(url) as first,
        lab.client(url) as second,
        sync_playwright() as play,
    ):
        browser = play.chromium.launch(args=["--disable-background-networking"])

        def request(user, path=BASE, data=None, status=200, **options):
            response = user.request(
                "GET" if data is None else "POST",
                path,
                json=data,
                timeout=165,
                **options,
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

        def register(user, label):
            fields = dict(
                email=label + "@example.test", password="Space2" + secrets.token_hex(12)
            )
            if user is owner:
                info = request(user, "auth/setup", dict(fields, setup_key=setup), 201)
            else:
                info = request(user, "auth/register", fields, 201)
            page = browser.new_page()
            page.set_default_timeout(15000)
            login = page.request.post(
                url + "/api/v1/auth/login",
                headers={"X-Requested-With": "aet-web"},
                data=fields,
            )
            assert login.status == 200
            page.goto(url)
            return info, page

        source, admin = register(owner, "admin")
        member, one = register(first, "early")
        public = source["workspace_id"]
        assert request(owner)["manage"] and not request(first)["manage"]
        published = publish(
            admin, service.model, service.secret, provider=config[0]["id"]
        )
        path = BASE + "/" + published["id"]
        version = {"version": 1}
        assert request(first, path)["capabilities"] == ["chat", "stream", "tools"]
        later, two = register(second, "late")
        assert request(second)["models"] == [published]
        request(first, path + "/disable", version, 403)
        request(first, path + "/impact", status=403)
        request(first, path + "/verify", version, 403)
        emit("release", live=live, version=published["version"], members=2)
        holder = uuid4()
        db.execute(
            "INSERT INTO queue_policy VALUES(1,%s,true,20,20,'sandbox')", (public,)
        )
        db.execute(
            """INSERT INTO executor VALUES (%s,sha256(%s),1,'direct','sandbox',
            clock_timestamp()+interval '10 minutes',gen_random_uuid(),gen_random_uuid(),true)""",
            (holder, secrets.token_bytes(32)),
        )
        bindings = []

        def submit(user, binding):
            selection = dict(binding, mode="chat")
            review = request(user, "chat/preview", selection)
            assert review["model_services"] and "message" in review["external_fields"]
            item = request(
                user,
                "tasks",
                dict(selection, command="submit", message="只回答整数。三加四等于几？",
                     fingerprint=review["fingerprint"]),
                headers={"Idempotency-Key": uuid4().hex},
            )
            return item["root_id"]

        for who, page in ((first, one), (second, two)):
            with ThreadPoolExecutor(3) as threads:
                copies = list(
                    threads.map(
                        lambda _: request(who, path + "/bind", version), range(3)
                    )
                )
            binding = bind(page)
            assert copies == [binding] * 3
            bindings.append(binding)
            root = submit(who, binding)
            offer = queue.scan(worker, holder)
            assert offer and offer.message.root_id == root
            ticket = queue.claim(worker, holder, offer, timedelta(seconds=120))
            assert ticket and queue.apply(worker, holder, ticket, "start")
            if not live:
                service.scenario = "plain"
            with ThreadPoolExecutor(1) as driver:
                driver.submit(
                    drive, worker, holder, ticket, Gateway(Broker("live", []))
                ).result()
            ledger = db.execute(
                """SELECT c.provider_request_id,c.generation_id,c.first_ms,c.outcome
                FROM model_call c JOIN task t USING(scope_id,task_id) WHERE t.root_id=%s""",
                (root,),
            ).fetchall()
            assert len(ledger) == 1 and ledger[0][3] == "completed"
            assert db.execute(
                """SELECT count(*) FROM expert_output o JOIN event e USING(scope_id,task_id,attempt_no,event_id)
                JOIN task t ON (t.scope_id,t.task_id)=(o.scope_id,o.task_id)
                WHERE t.root_id=%s AND e.kind='task.done' AND length(o.body)>0""",
                (root,),
            ).fetchone() == (1,)
            emit(
                "turn",
                root=root,
                ledger=ledger,
                resource=binding["resource_id"],
                attempts=1,
            )
        assert bindings[0] != bindings[1]
        assert request(owner, path + "/impact") == dict(references=2, pending=0)
        assert not db.execute(
            "SELECT has_table_privilege('aet_identity','space_credential','SELECT')"
        ).fetchone()[0]
        assert db.execute("SELECT count(*) FROM space_credential").fetchone() == (1,)
        if not live:
            service.scenario = "ok"
            shared = str(
                db.execute("""INSERT INTO workspace(org_id,kind,name) VALUES(1,'shared','研究')
                RETURNING workspace_id""").fetchone()[0]
            )
            db.execute(
                "INSERT INTO membership(org_id,workspace_id,principal_id,is_admin) VALUES(1,%s,%s,true)",
                (shared, source["principal_id"]),
            )
            request(owner, "auth/workspace", dict(workspace_id=shared))
            request(owner, path, status=404)
            request(owner, path + "/bind", version, 404)
            draft = dict(
                provider="local-vllm",
                credential=service.secret,
                model=service.model,
                protocol="chat",
                context_limit=2048,
            )
            duplicate = request(owner, BASE, draft, 201)
            other = BASE + "/" + duplicate["id"]
            assert duplicate["version"] == 1
            assert request(owner, other + "/verify", version)["status"] == "verified"
            request(owner, other + "/publish", version)
            request(first, other, status=404)
            request(first, other + "/bind", version, 404)
            request(owner, "auth/workspace", dict(workspace_id=public))
            bad = request(
                owner, BASE, dict(draft, credential=secrets.token_hex(26)), 201
            )
            bad_path = BASE + "/" + bad["id"]
            rejected = request(owner, bad_path + "/verify", dict(version=2))
            assert rejected["status"] == "failed"
            assert "拒绝访问" in rejected["reason"]
            request(owner, bad_path + "/publish", dict(version=2), 409)
            assert request(second, path)["status"] == "published"
            emit("spaces", cross_read=404, cross_bind=404, invalid_publish=409)
            service.secret = secrets.token_hex(27)
            rotated = request(owner, BASE, dict(draft, credential=service.secret), 201)
            target = BASE + "/" + rotated["id"]
            assert rotated["version"] == 3
            assert (
                request(owner, target + "/verify", dict(version=3))["status"]
                == "verified"
            )
            assert (
                request(owner, target + "/publish", dict(version=3))["status"]
                == "published"
            )
            assert request(first, path + "/bind", version) == bindings[0]
            credentials = db.execute(
                """SELECT count(DISTINCT credential_version),count(DISTINCT route_ref)
                FROM space_release WHERE workspace_id=%s AND status='published'""",
                (public,),
            ).fetchone()
            assert credentials == (2, 2)
            emit("rotation", published=[1, 3], previous_binding_unchanged=True)
            timings = {"catalog": [], "bind": []}
            for _ in range(5):
                for kind in timings:
                    start = perf_counter()
                    if kind == "catalog":
                        assert len(request(first)["models"]) == 2
                    else:
                        assert request(first, path + "/bind", version) == bindings[0]
                    timings[kind].append(round(1000 * (perf_counter() - start), 2))
            emit(
                "timing",
                samples_ms=timings,
                median_ms={k: median(v) for k, v in timings.items()},
            )
        db.execute(
            "UPDATE membership SET is_admin=true WHERE workspace_id=%s AND principal_id=%s",
            (public, later["principal_id"]),
        )
        db.execute(
            "UPDATE membership SET is_admin=false WHERE workspace_id=%s AND principal_id=%s",
            (public, source["principal_id"]),
        )
        request(owner, path + "/disable", version, 403)
        assert request(second, path + "/bind", version) == bindings[1]
        db.execute(
            "UPDATE membership SET enabled=false WHERE workspace_id=%s AND principal_id=%s",
            (public, member["principal_id"]),
        )
        denied = first.get(path, headers={"X-Workspace-Id": public})
        assert denied.status_code in (401, 403)
        queued = submit(second, bindings[1])
        assert request(second, path + "/impact") == dict(references=2, pending=1)
        before = (
            db.execute("SELECT count(*) FROM model_call").fetchone()
            if live
            else len(service.book)
        )
        disable(two, 1, lab.OUT / name)
        assert request(second, path)["status"] == "disabled"
        request(second, path + "/bind", version, 409)
        offer = queue.scan(worker, holder)
        if offer:
            ticket = queue.claim(worker, holder, offer, timedelta(seconds=90))
            if ticket and queue.apply(worker, holder, ticket, "start"):
                from app.catalog.space_models import for_execution
                from contracts.models import Blocked

                with queue.execution(worker, holder, ticket) as scope:
                    try:
                        for_execution(worker, scope, ticket.offer.message, None)
                    except Blocked as exc:
                        assert exc.code == "model_disabled"
                    else:
                        raise AssertionError("disabled release still runnable")
        if live:
            assert db.execute("SELECT count(*) FROM model_call").fetchone() == before
        else:
            assert len(service.book) == before
        assert db.execute(
            """SELECT count(*) FROM model_call JOIN task USING(scope_id,task_id)
            WHERE root_id=%s""",
            (queued,),
        ).fetchone() == (0,)
        assert db.execute(
            """SELECT count(*) FROM space_reference x JOIN resource_version v
            USING(scope_id,resource_id,version) WHERE x.workspace_id=%s AND v.revoked_at IS NULL""",
            (public,),
        ).fetchone() == (0,)
        emit(
            "disabled",
            references=2,
            pending=1,
            revoked=denied.status_code,
            extra_requests=0,
        )
        browser.close()


if __name__ == "__main__":
    if "--live" in sys.argv:
        from deploy.dev.model import live_model

        exercise(sys.argv[1], live_model(), True)
    else:
        original = Handler.chat

        def chat(self, generation, text, call, stream):
            if self.server.scenario == "plain":
                text, call = "7", None
            return original(self, generation, text, call, stream)

        with peer() as local, patch.object(Handler, "chat", chat):
            local.context_limit = 2048
            exercise(sys.argv[1], local, False)
