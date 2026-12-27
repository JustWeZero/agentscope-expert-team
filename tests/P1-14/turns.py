"""Formal browser, isolated database and either the authorized local model or loopback peer."""

import re
import secrets
import sys
from pathlib import Path
from time import monotonic
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "P1-13"))
from browser import login
from lab13 import emit, lab

from deploy.dev.first_run import background


def run(mode):
    assert mode in ("live", "controlled")
    with (
        lab(mode) as (
            admin,
            db,
            pool,
            gateway,
            store,
            expert,
            server,
            api,
            accounts,
            _,
        ),
        background(pool, db, gateway, store),
        sync_playwright() as pw,
    ):
        if server:
            server.capture_turn = True
            server.send_reasoning = True
            server.delay = 0.42
        base = api.split("api/v1")[0]
        browser = pw.chromium.launch()
        desktop = {"width": 1180, "height": 770}
        page = browser.new_page(viewport=desktop)
        errors = []
        page.on("pageerror", lambda e: errors.append(type(e).__name__))
        login(page, base, accounts["owner"])
        test = page.get_by_test_id

        def button(name):
            return page.get_by_role("button", name=name, exact=True)

        choose = page.get_by_label("选择预置专家")
        resource = str(expert.resource_id)
        expect(choose).to_have_value(resource)
        expect(choose.locator("option")).to_have_text(["简答专家"])
        expect(button("模型供应商")).to_have_count(0)
        assert page.request.get(api + "providers").status == 404
        headers = {"X-Requested-With": "aet-web", "Content-Type": "application/json"}
        member = browser.new_page()
        login(member, base, accounts["member"])
        effort = page.get_by_label("思考强度")
        nav = page.get_by_role("navigation", name="最近对话")
        meter = test("context")

        def check_meter():
            expect(meter).to_be_visible()
            expect(meter).to_contain_text("2,048")
            expect(meter).to_contain_text(re.compile(r"\d+(?:\.\d+)?\s*%"))
            expect(meter).to_contain_text("累计")

        def send(message, level):
            effort.select_option(level)
            test("message").fill(message)
            with page.expect_response(api + "tasks") as pending:
                test("send").click()
            assert pending.value.status == 200, pending.value.status
            receipt = pending.value.json()
            page.wait_for_url(base + "?task=" + receipt["root_id"])
            return receipt

        def done(receipt, index):
            page.wait_for_selector("article:not([data-state=active])", timeout=110000)
            snapshot = page.request.get(api + "tasks/" + receipt["root_id"]).json()
            assert snapshot["state"] == "done", (
                snapshot["state"],
                snapshot.get("blocked"),
            )
            expect(test("answer")).to_have_text(snapshot["answer"])
            expect(test("history")).to_have_count(index)
            stats = snapshot["stats"]
            assert (
                stats["elapsed_ms"] > 0
                and stats["input_tokens"] > 0
                and stats["output_tokens"] > 0
            )
            expect(test("stats").last).to_contain_text("毫秒/输出 Token")
            check_meter()
            emit("done", index=index, level=snapshot["effort"], **stats)
            return snapshot["answer"]

        code = str(secrets.randbelow(900000) + 100000)
        first = "请记住我的编号是" + code + "，仅回复“记住了”。"
        follow = "我刚才给你的编号是什么？仅回复六位数字。"
        start = monotonic()
        one = send(first, "off")
        a = done(one, 0)
        expect(test("reasoning")).to_have_count(0)
        first_ms = round(1000 * (monotonic() - start))
        conversation = api + "conversations/" + one["conversation_id"]
        title = "编号回忆测试"
        renamed = nav.get_by_role("button", name=title, exact=True)
        nav.get_by_text(first, exact=True).hover()
        button("对话操作").click()
        button("重命名").click()
        page.get_by_label("对话标题").fill(title)
        with page.expect_response(conversation) as saved:
            button("保存").click()
        assert saved.value.request.method == "PATCH" and saved.value.ok
        assert (
            page.request.patch(
                conversation, headers=headers, data={"title": "   "}
            ).status
            == 422
        )
        assert page.request.delete(conversation).status == 403
        expect(renamed).to_be_visible()
        page.reload()
        expect(renamed).to_be_visible()
        expect(test("answer")).to_have_text(a)

        def inaccessible(request, receipt):
            task = api + "tasks/" + receipt["root_id"]
            for suffix in ("", "/stream?after=0", "/events?after=0"):
                assert request.get(task + suffix).status == 404, suffix
            url = api + "task-receipts/" + receipt["receipt_id"]
            assert request.get(url).status == 404

        inaccessible(member.request, one)
        denied = member.request.patch(
            conversation, headers=headers, data={"title": "越权修改"}
        )
        assert denied.status == 404
        assert member.request.delete(conversation, headers=headers).status == 404
        start = monotonic()
        two = send(follow, "low")
        expect(test("reasoning-text")).to_be_visible(timeout=60000)
        expect(test("answer")).to_have_count(0)
        b = done(two, 1)
        expect(button("思考过程")).to_have_attribute("aria-expanded", "false")
        button("思考过程").click()
        expect(test("reasoning-text")).to_be_visible()
        thought = test("reasoning-text").inner_text()
        assert thought.strip()
        if server:
            assert thought == "检查所给信息。" and thought not in b
        emit("reasoning", mode=mode, chars=len(thought), separate=True)
        second_ms = round(1000 * (monotonic() - start))
        assert one["conversation_id"] == two["conversation_id"]
        assert one["root_id"] != two["root_id"]
        if server:
            assert server.effort == "low"
            assert server.last_messages[1:] == [
                {"role": "user", "content": first},
                {"role": "assistant", "content": a},
                {"role": "user", "content": follow},
            ]
        else:
            assert code in b
        expect(renamed).to_be_visible()
        expect(button("对话操作")).to_have_count(1)
        button("新对话").click()
        choose.select_option(label="简答专家")
        test("message").fill("另一对话的草稿")
        page.go_back()
        expect(test("answer")).to_have_text(b)
        expect(test("message")).to_have_value("")
        page.goto(base + "?task=" + one["root_id"])
        page.wait_for_url(base + "?task=" + two["root_id"])
        page.reload()
        expect(test("history")).to_have_count(1)
        expect(test("stats")).to_have_count(2)
        expect(effort).to_have_value("low")
        button("思考过程").click()
        assert test("reasoning-text").inner_text() == thought
        expect(test("answer")).to_have_text(b)
        expect(renamed).to_be_visible()
        page.set_viewport_size({"width": 375, "height": 780})
        check_meter()
        assert page.evaluate(
            "document.documentElement.scrollWidth <= innerWidth && document.querySelector('.toolbar').scrollWidth <= innerWidth"
        )
        button("开始新对话").click()
        expect(test("history")).to_have_count(0)
        button("打开菜单").click()
        renamed.click()
        expect(test("answer")).to_have_text(b)
        expect(test("history")).to_have_count(1)
        page.set_viewport_size(desktop)
        emit(
            "continuation",
            first_ms=first_ms,
            second_ms=second_ms,
            recall=True,
            reopened=True,
            mobile=True,
            renamed=True,
            context=True,
        )
        if server:
            server.delay = 1.5
        three = send("请详细列出二十项家庭旅行的准备事项，每项至少三句话。", "medium")
        expect(test("history").get_by_test_id("reasoning")).to_have_count(1)
        expect(test("progress")).to_be_visible(timeout=65000)

        def resubmit():
            return page.request.post(
                api + "tasks",
                headers=headers | {"Idempotency-Key": str(uuid4())},
                data={
                    "command": "submit",
                    "message": "busy",
                    "resource_id": resource,
                    "version": 1,
                    "conversation_id": one["conversation_id"],
                },
            )

        assert resubmit().json()["error"]["code"] == "conversation_busy"
        test("cancel").click()
        expect(page.locator("article[data-state=cancelled]")).to_be_visible()
        page.reload()
        expect(page.locator("article[data-state=cancelled]")).to_be_visible()
        assert three["conversation_id"] == one["conversation_id"]
        assert (
            page.request.get(api + "tasks/" + three["root_id"]).json()["reasoning"]
            is None
        )
        expect(test("reasoning")).to_have_count(1)
        receipts = [one, two, three]
        if server:
            server.delay = 0
            four = send("继续。", "high")
            done(four, 3)
            receipts.append(four)
            assert len(server.last_messages) == 6 and server.effort == "high"
            assert thought not in str(server.last_messages)
            assert len(server.book) == 4
        calls = admin.execute("SELECT count(*) FROM model_call").fetchone()[0]
        assert calls == (4 if server else 3)
        renamed.hover()
        button("对话操作").click()
        button("删除").click()
        with page.expect_response(conversation) as deleted:
            button("确认删除").click()
        assert deleted.value.request.method == "DELETE" and deleted.value.ok
        expect(renamed).to_have_count(0)
        expect(test("dialogue")).to_have_count(0)
        expect(choose).to_have_value(resource)
        assert page.request.get(api + "conversations").json()["recent"] == []
        for receipt in receipts:
            inaccessible(page.request, receipt)
        after_delete = resubmit()
        assert after_delete.status == 404, after_delete.status
        assert admin.execute("SELECT count(*) FROM model_call").fetchone()[0] == 0
        assert not errors
        emit(
            "PASS", mode=mode, calls=calls, cancelled=True, deleted=True, isolation=True
        )
        browser.close()


if __name__ == "__main__":
    run(sys.argv[1])
