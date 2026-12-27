"""Distribute to a future space, accept its invitation, run the received expert, then revoke."""

import json
import os
import secrets
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "P1-25"))
from onsite import Handler, lab, peer, runner_role
from panel import button
from auth import credentials
from driver import drive
from app.models.broker import Broker
from app.models.gateway import Gateway
from app.scheduler import queue

lab.OUT = HERE / ".runtime"
HEADERS = {"X-Requested-With": "aet-web"}


def panel(page, url, fields, workspace_id):
    logged = page.request.post(
        url + "/api/v1/auth/login",
        headers=HEADERS,
        data=fields | dict(workspace_id=workspace_id),
    )
    assert logged.status == 200 and logged.json()["workspace_id"] == workspace_id
    page.goto(url)
    if page.viewport_size["width"] < 600:
        button(page, "打开菜单").click()
    button(page, "智能体中心").click()
    button(page, "组织预置").click()
    view = page.get_by_role("dialog", name="组织预置")
    expect(view).to_be_visible()
    return view


def exercise(name, service, live):
    config = [dict(id="local-vllm", label="本机验证", base=service.base)]
    out = lab.OUT / name
    out.mkdir(parents=True, exist_ok=False)
    with (
        patch.dict(
            os.environ,
            AET_MASTER_KEY=secrets.token_hex(32),
            AET_MODEL_TARGETS=json.dumps(config),
            TASK_ADMISSION_OPEN="1",
        ),
        lab.environment(name) as (url, db, setup, emit),
        lab.client(url) as owner,
        lab.client(url) as member,
        runner_role(db) as worker,
        sync_playwright() as play,
    ):

        def call(user, path, body=None, status=200, **headers):
            res = user.request(
                "GET" if body is None else "POST",
                path,
                json=body,
                headers=headers,
                timeout=180,
            )
            assert res.status_code == status, (
                path,
                res.status_code,
                res.headers.get("x-request-id"),
            )
            assert service.secret not in res.text and service.base not in res.text
            return res.json() if res.content else None

        manager, guest = credentials("author"), credentials("reader")
        source = call(owner, "auth/setup", manager | dict(setup_key=setup), 201)
        user = call(member, "auth/register", guest, 201)
        private = next(
            w["workspace_id"] for w in source["workspaces"] if w["kind"] == "personal"
        )
        call(owner, "auth/workspace", dict(workspace_id=private))
        model = call(
            owner,
            "models",
            dict(
                provider="local-vllm",
                credential=service.secret,
                model=service.model,
                context_limit=2048,
                protocol="chat",
                max_output_tokens=384,
                temperature=0.0,
                stream=True,
            ),
            201,
        )
        for op, status in (("verify", "verified"), ("publish", "published")):
            result = call(
                owner,
                "models/" + model["id"] + "/" + op,
                dict(version=model["version"]),
            )
            assert result["status"] == status, (op, result.get("reason"))
        model_ref = call(owner, "agents")["options"]["models"][0]["ref"]
        author = call(
            owner,
            "agents",
            dict(
                kind="native",
                name="算术核验员",
                instructions="只回答结果，使用阿拉伯数字。",
                model=model_ref,
            ),
            201,
            **{"Idempotency-Key": uuid4().hex},
        )
        item = "agents/" + author["id"]
        tag = owner.get(item + "/draft").headers["etag"]
        call(owner, item + "/releases", dict(name="初版"), **{"If-Match": tag})
        assert not call(member, "agents")["items"]
        browser = play.chromium.launch(args=["--disable-background-networking"])
        errors = []
        admin = browser.new_page()
        admin.on("pageerror", lambda e: errors.append(str(e)))
        view = panel(admin, url, manager, private)
        button(view, "分发版本").click()
        view.get_by_label("来源版本").select_option(index=1)
        view.get_by_label("全部现有空间").check()
        view.get_by_label("包含以后新建的空间").check()
        button(view, "预览依赖和范围").click()
        expect(button(view, "确认分发")).to_be_enabled()
        view.screenshot(path=out / "preview.png")
        button(view, "确认分发").click()
        expect(view.get_by_role("status")).to_contain_text("已应用")
        expect(button(view, "撤回分发")).to_be_enabled()
        assert service.secret not in view.inner_text()
        created = call(owner, "spaces", dict(name="新建协作空间"), 201)
        wid = created["workspace_id"]
        group = "spaces/" + wid
        call(
            owner, group + "/invitations", dict(principal_id=user["principal_id"]), 201
        )
        joined = call(member, "auth/login", guest)
        assert joined["workspace_id"] == wid
        receiver = browser.new_page(viewport={"width": 390, "height": 844})
        receiver.on("pageerror", lambda e: errors.append(str(e)))
        personal = panel(receiver, url, guest, wid)
        expect(button(personal, "复制为草稿")).to_be_enabled()
        personal.screenshot(path=out / "copy.png")
        with receiver.expect_response("**/presets/*/copy") as copied:
            button(personal, "复制为草稿").click()
        assert copied.value.ok
        expect(personal.get_by_role("status")).to_contain_text("重新绑定")
        clone = call(member, "agents/" + copied.value.json()["id"] + "/draft")
        assert not any(
            clone["content"].get(k) for k in ("model", "connection", "tools", "skills")
        )
        choices = call(member, "agents")
        assert not choices["options"]["models"]
        (received,) = call(member, "presets")["items"]
        assert received["name"] == "算术核验员"
        assert not errors, errors
        emit(
            "received",
            future=True,
            invited=True,
            copied_credentials=0,
            exposed_models=0,
        )
        holder = uuid4()
        db.execute(
            "INSERT INTO queue_policy VALUES(1,%s,true,20,20,'sandbox') ON CONFLICT DO NOTHING",
            (wid,),
        )
        db.execute(
            """INSERT INTO executor VALUES(%s,sha256(%s),1,'direct','sandbox',
                  clock_timestamp()+interval '5 minutes',gen_random_uuid(),gen_random_uuid(),true)""",
            (holder, secrets.token_bytes(32)),
        )
        if not live:
            service.scenario = "plain"
        target = dict(resource_id=received["resource_id"], version=received["version"])
        command = dict(target, command="submit", message="三加四等于几？只回答数字。")
        receipt = call(member, "tasks", command, **{"Idempotency-Key": uuid4().hex})
        offer = queue.scan(worker, holder)
        assert offer and offer.message.root_id == receipt["root_id"]
        ticket = queue.claim(worker, holder, offer, timedelta(seconds=120))
        assert ticket and queue.apply(worker, holder, ticket, "start")
        with ThreadPoolExecutor(1) as pool:
            pool.submit(
                drive, worker, holder, ticket, Gateway(Broker("live", []))
            ).result()
        call(member, "auth/login", guest | dict(workspace_id=wid))
        snap = call(member, "conversations/" + receipt["conversation_id"])
        assert snap["state"] == "done" and "7" in snap["answer"]
        ledger = db.execute(
            "SELECT provider_request_id,generation_id,first_ms,outcome FROM model_call"
        ).fetchall()
        assert len(ledger) == 1 and ledger[0][3] == "completed"
        emit("turn", live=live, ledger=ledger, refreshed=True, answer_matches=True)
        admin.once("dialog", lambda d: d.accept())
        button(view, "撤回分发").click()
        expect(view.get_by_role("status")).to_contain_text("已撤回")
        assert call(member, "presets")["items"] == []
        denied = member.post(
            "tasks", json=command, headers={"Idempotency-Key": uuid4().hex}
        )
        assert denied.status_code in (403, 404, 409)
        assert db.execute("SELECT count(*) FROM model_call").fetchone() == (1,)
        assert not errors
        emit("revoke", status=denied.status_code, new_requests=0)
        browser.close()


if __name__ == "__main__":
    assert __debug__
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
        original = Handler.chat

        def chat(self, generation, text, call, stream):
            if self.server.scenario == "plain":
                text, call = "7", None
            return original(self, generation, text, call, stream)

        with peer() as server, patch.object(Handler, "chat", chat):
            server.context_limit = 2048
            exercise(sys.argv[1], server, False)
