"""X14. Issue two authenticated trials, hide one, and stop each by its exact receipt."""

import os
import runpy
import secrets
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
from pydantic import SecretStr

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "P2-01/web"))
from verify import (
    button,
    credentials,
    lab,
    new,
    open_center,
    register,
    response,
    save,
    Broker,
    Connection,
    publish,
    scope,
)

lab.OUT = HERE / ".runtime"
peer = runpy.run_path(str(HERE.parents[1] / "P1-20/protocol/peer.py"))["peer"]


def run(tag):
    out = lab.OUT / tag
    out.mkdir(parents=True)
    with (
        patch.dict(os.environ, TASK_ADMISSION_OPEN="1"),
        lab.environment(tag) as (url, db, key, emit),
        lab.client(url) as owner,
        peer() as model,
        sync_playwright() as pw,
        pw.chromium.launch() as browser,
    ):
        admin = owner.post("auth/setup", json=credentials("owner") | {"setup_key": key})
        assert admin.status_code == 201
        page, member = register(browser, url, "tester")
        route = Connection(
            scope(db, member),
            uuid4(),
            "fixture",
            model.model,
            "controlled",
            model.base + "/chat/completions",
            uuid4(),
            True,
            False,
        )
        publish(
            db,
            scope(db, admin.json()),
            Broker("controlled", [(route, SecretStr(model.secret))]),
            route,
            name="试跑测试模型",
            context_limit=2048,
        )
        db.execute(
            "INSERT INTO queue_policy VALUES(1,%s,true,20,20,'sandbox')",
            (member["workspace_id"],),
        )
        db.execute(
            """INSERT INTO executor VALUES(%s,sha256(%s),1,'direct','sandbox',
               clock_timestamp()+interval '5 minutes',gen_random_uuid(),gen_random_uuid(),true)""",
            (uuid4(), secrets.token_bytes(32)),
        )
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(url)
        open_center(page)
        new(page, "native", "试跑核验员")
        button(page, "资源与限制").click()
        page.get_by_label("模型", exact=True).select_option(index=1)
        draft = save(page)
        button(page, "试跑").click()
        dialog = page.get_by_role("dialog", name="草稿试跑")
        expect(dialog).to_be_visible()
        api = url + "/api/v1/"

        def read(path):
            r = page.request.get(api + path)
            assert r.ok, (path, r.status)
            return r.json()

        def start(text):
            dialog.get_by_label("试跑输入").fill(text)
            with response(page, "POST", "/trials/plan") as plan:
                button(dialog, "核对本次权限").click()
            assert plan.value.status == 201, plan.value.text()
            result = plan.value.json()
            assert result["mode"] == "simulate" and result["revision"] == 1
            assert result["external_fields"]
            expect(dialog.get_by_text("外发字段", exact=False)).to_be_visible()
            assert text not in str(read("conversations"))
            dialog.screenshot(path=out / "plan.png")
            with response(page, "POST", "/trials") as created:
                button(dialog, "开始模拟试跑").click()
            assert created.value.status == 201, created.value.text()
            item = created.value.json()
            assert item["agent_id"] == draft["id"]
            expect(button(dialog, "停止试跑")).to_be_enabled()
            expect(dialog.get_by_text(text, exact=True)).to_be_visible()
            return item["id"]

        def state(i):
            return read("trials/" + i)["snapshot"]["state"]

        def stop(i):
            page.once("dialog", lambda d: d.accept())
            with response(page, "POST", f"/trials/{i}/stop") as sent:
                button(dialog, "停止试跑").click()
            assert sent.value.ok
            expect(
                dialog.get_by_role("status").filter(has_text="已停止")
            ).to_be_visible()
            assert state(i) == "cancelled"

        first = start("只用于试跑的第一条消息")
        button(dialog, "清空显示").click()
        expect(dialog.get_by_text("已清空显示", exact=False)).to_be_visible()
        assert state(first) == "active" and not read("trials")["items"]
        second = start("只用于试跑的第二条消息")
        assert first != second
        stop(second)
        assert state(first) == "active"
        dialog.get_by_label("全部历史").check()
        dialog.get_by_role("button", name=f"#{first} · 模拟试跑").click()
        expect(button(dialog, "停止试跑")).to_be_enabled()
        dialog.screenshot(path=out / "separate.png")
        stop(first)
        assert not errors, errors
        assert not model.book
        assert "只用于试跑" not in str(read("conversations"))
        assert db.execute("select count(*) from model_call").fetchone() == (0,)
        emit("isolated", trials=2, hidden_kept_running=True, stopped=2, model_calls=0)


if __name__ == "__main__":
    run(sys.argv[1])
