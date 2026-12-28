"""End-to-end promotion of a summary, cancellation and failure boundaries."""

import secrets
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "P1-13"))
from browser import login
from lab13 import emit, lab

from deploy.dev.first_run import background
from deploy.dev.model import deepseek_file


def run(mode, *, reconcile=None):
    assert mode in ("controlled", "live")
    with (
        lab(mode) as (admin, db, pool, gateway, store, _, server, api, accounts, _),
        background(pool, db, gateway, store),
        sync_playwright() as pw,
    ):
        if server:
            server.capture_turn = True
        requests = []
        gateway.audit = lambda *record: requests.append(record)
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 1280, "height": 810})
        page = context.new_page()
        base = api.split("api/v1")[0]
        login(page, base, accounts["owner"])
        test = page.get_by_test_id
        expect(test("context")).to_contain_text("2,048")

        def send(text):
            test("message").fill(text)
            with page.expect_response(api + "tasks") as posted:
                test("send").click()
            result = posted.value.json()
            page.wait_for_url(base + "?task=" + result["root_id"])
            expect(test("question")).to_have_text(text)
            return api + "tasks/" + result["root_id"]

        def done(path):
            page.wait_for_selector("article:not([data-state=active])", timeout=115000)
            row = page.request.get(path).json()
            emit(
                "turn",
                state=row["state"],
                context=row["context"],
                stats=row["stats"],
                history=len(row["history"]),
            )
            assert row["state"] == "done", row["blocked"]
            expect(test("answer")).to_have_text(row["answer"])
            return row

        code = str(secrets.randbelow(900000) + 100000)
        official = mode == "live" and deepseek_file() is not None
        # Trigger the 70% threshold but leave space for the summary
        # instructions and its 256-token reserve in one chunk.
        filler = "x" * 1290 if server else " ping" * 1410
        if official:
            filler = "x" * 1316
        long = (
            "我的唯一项目编号是"
            + code
            + "。后面的重复字仅用于填充，请记住编号。"
            + filler
            + "。只回复“已记住”。"
        )
        one = done(send(long))
        assert not one["context"]["compressions"]
        # DeepSeek has no local tokenizer. Its admission threshold is in
        # estimated bytes, while the UI displays actual billed tokens.
        if official:
            assert len(long.encode()) >= 1434
        elif not server:
            assert one["context"]["used"] >= 1434
        if server:
            server.scenario = "drop"
            failed = send("检查压缩失败")
            expect(page.locator("article[data-state=failed]")).to_be_visible(
                timeout=40000
            )
            assert len(server.book) == 2
            emit("summary_interrupted", requests=len(server.book), automatic_retries=0)
            assert not admin.execute("SELECT 1 FROM context_summary").fetchone()
            assert page.request.get(failed).json()["context"]["partial"] is True
            assert page.request.get(failed).json()["history"][0]["message"] == long
            server.scenario = "ok"
            server.delay = 0.35
        follow = send("刚才我的项目编号是什么？请只回答编号。")
        two = done(follow)
        summary = admin.execute("SELECT body FROM context_summary").fetchall()
        assert len(summary) == 1
        assert two["history"][0]["message"] == long
        assert two["context"]["compressions"] == 1
        assert (
            two["context"]["cumulative"]
            == admin.execute(
                "SELECT sum(input_tokens+output_tokens) FROM model_call"
            ).fetchone()[0]
        )
        final, billed = admin.execute(
            """SELECT sum(input_tokens+output_tokens) FILTER (WHERE final_request_id IS NOT NULL),
                      sum(input_tokens+output_tokens)
               FROM model_call m LEFT JOIN expert_output o ON o.final_request_id=m.request_id
               WHERE m.task_id=%s""",
            (int(two["task"]["task_id"]),),
        ).fetchone()
        assert two["context"]["used"] == final
        assert two["stats"]["input_tokens"] + two["stats"]["output_tokens"] == billed
        assert billed > final
        assert two["context"]["used"] < two["context"]["limit"]
        if server:
            assert summary[0][0] in server.last_messages[1]["content"]
            assert filler not in str(server.last_messages)
        else:
            assert code in summary[0][0] and code in two["answer"]
            assert two["context"]["used"] < one["context"]["used"]
        expect(test("context")).to_contain_text("已压缩")
        page.reload()
        expect(test("context")).to_contain_text("已压缩")
        expect(test("answer")).to_have_text(two["answer"])
        three = done(send("继续，仅重复该编号。"))
        assert three["context"]["compressions"] == 1
        calls = admin.execute(
            "SELECT task_id,request_no,purpose,outcome FROM model_call ORDER BY task_id,request_no"
        ).fetchall()
        assert len(calls) == (5 if server else 4), calls
        if reconcile:
            reconcile(admin, requests, server, two, three)
        if server:
            assert filler not in str(server.last_messages) and len(server.book) == 5
            observer = context.new_page()
            observer.goto(page.url)
            expect(observer.get_by_test_id("answer")).to_be_visible()
            server.delay = 2
            active = send("这条将删除")
            expect(test("progress")).to_be_visible(timeout=45000)

            def button(name):
                return page.get_by_role("button", name=name, exact=True)

            button("对话操作").click()
            button("删除").click()
            button("确认删除").click()
            expect(test("dialogue")).to_have_count(0)
            expect(observer.get_by_test_id("dialogue")).to_have_count(0)
            assert page.request.get(active).status == 404
            assert not admin.execute("""SELECT 1 FROM conversation UNION ALL SELECT 1 FROM root_task
                UNION ALL SELECT 1 FROM revision UNION ALL SELECT 1 FROM task
                UNION ALL SELECT 1 FROM checkpoint UNION ALL SELECT 1 FROM context_summary
                UNION ALL SELECT 1 FROM expert_output UNION ALL SELECT 1 FROM outbox""").fetchone()
            assert not admin.execute(
                "SELECT 1 FROM receipt WHERE receipt_id IS NOT NULL OR input_hash IS NOT NULL"
            ).fetchone()
            emit("deleted_active", observer_cleared=True)
        else:
            assert code in three["answer"]
        browser.close()
    emit("PASS", mode=mode, summary_reused=True, shutdown=True)


if __name__ == "__main__":
    run(sys.argv[1])
