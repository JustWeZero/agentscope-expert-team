"""X09. Compare native SSE frames, rendered history and authoritative snapshots."""

import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from observe import compare, connected, cut, observe, restored, stopped, streams

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "server"))
from dual import emit, session


def login(browser, url, credentials):
    page = browser.new_page(viewport={"width": 1366, "height": 1080})
    page.goto(url)
    page.get_by_test_id("email").fill(credentials["email"])
    page.get_by_test_id("password").fill(credentials["password"])
    page.get_by_test_id("submit").click()
    expect(page.get_by_test_id("home")).to_be_visible()
    observe(page)
    return page


def submit(page, text):
    page.get_by_test_id("message").fill(text)
    with page.expect_response("**/api/v1/tasks") as sent:
        page.get_by_test_id("send").click()
    assert sent.value.status == 200
    return sent.value.json()


def replay(page, current):
    rows = compare(page, current)
    received = page.evaluate("frames.map(e => [e.event_id, e.kind, e.step_no, e.call_no, e.ordinal])")
    assert [e[1] for e in received if e[1].startswith("tool.")] == [
        "tool.started", "tool.delta", "tool.finished"
    ] * 2, received
    assert [e[2] for e in received if e[1] == "tool.finished"] == [2, 4]
    assert set(rows).issubset({e[0] for e in received})
    assert len(rows) == len(set(rows))
    page.evaluate("""() => {
        const source = streams.at(-1)
        for (const e of frames.slice().reverse()) {
            source.dispatchEvent(new MessageEvent('task', {data: JSON.stringify(e)}))
        }
    }""")
    assert compare(page, current) == rows
    expect(page.get_by_test_id("tool-result")).to_have_count(2)
    expect(page.get_by_test_id("intermediate")).to_have_count(2)
    expect(page.get_by_test_id("answer")).to_have_count(0)
    emit("replay", frames=received, displayed=rows, duplicate_cards=0, premature_answers=0)


def check(name):
    out = HERE / ".runtime" / name
    out.mkdir(parents=True)
    with (
        session() as (url, credentials, user, admin, store, db, model, run),
        ThreadPoolExecutor(1) as threads,
        sync_playwright() as pw,
    ):
        browser = pw.chromium.launch()
        first = login(browser, url, credentials)
        text = "请两次读取同一记录，核对后只给出八位编号。"
        receipt = submit(first, text)
        chat = "conversations/" + receipt["conversation_id"]
        task = "tasks/" + receipt["root_id"]
        connected(first, task)
        second = login(browser, url, credentials)
        second.get_by_role("button", name=text, exact=True).click()
        connected(second, chat)
        emit("browser", chromium=browser.version, pages=2, origin="loopback", task=task, conversation=chat)
        model.finish_gate.clear()
        job = threads.submit(run)
        try:
            while not model.waiting.wait(0.2):
                if job.done():
                    job.result()
                    raise AssertionError("模型未进入第二轮工具回填")
            current = user.get(chat).json()
            assert current["state"] == "active" and current["answer"] is None
            for page in [first, second]:
                replay(page, current)
            first.screenshot(path=out / "active.png")
            with second.expect_response(url + "/api/v1/" + chat) as recovered:
                second.evaluate("""() => {
                    const source = streams.at(-1)
                    const cursor = document.querySelector('[data-cursor]').dataset.cursor
                    const e = { ...frames.at(-1), previous:'0', event_id:String(BigInt(cursor) + 3n) }
                    source.dispatchEvent(new MessageEvent('task', {data: JSON.stringify(e)}))
                }""")
            assert recovered.value.status == 200
            connected(second, chat)
            compare(second, current)
            emit("gap", reloaded=recovered.value.json()["cursor"], expected=current["cursor"])
            a, b = cut(first), cut(second)
        finally:
            model.finish_gate.set()
        first.context.set_offline(False)
        second.context.set_offline(False)
        job.result(timeout=30)
        final = user.get(chat).json()
        assert final["state"] == "done" and final["answer"] == model.number
        assert len(model.book) == 3
        assert admin.execute("SELECT count(*),count(DISTINCT lease_epoch) FROM model_call").fetchone() == (3, 1)
        for page, previous in [(first, a), (second, b)]:
            restored(page, previous)
            connected(page, chat)
            expect(page.get_by_test_id("answer")).to_have_text(model.number)
            expect(page.get_by_test_id("answer")).to_have_count(1)
            rows = compare(page, final)
            emit("done", cursor=final["cursor"], displayed=rows, subscriptions=streams(page), resumed_at=previous,
                 answers=1, calls=2, leases=1, model_http=3)
        second.screenshot(path=out / "done.png")
        later = submit(first, "不用继续查询。")
        assert later["conversation_id"] == receipt["conversation_id"]
        expect(second.get_by_test_id("question")).to_have_text("不用继续查询。")
        expect(second.get_by_test_id("history")).to_have_count(1)
        connected(second, chat)
        first.get_by_test_id("cancel").click()
        for page in [first, second]:
            expect(page.get_by_test_id("dialogue")).to_have_attribute("data-state", "cancelled")
            connected(page, chat)
            page.evaluate("""view => {
                const source = streams.at(-1)
                const e = { ...frames[0], root_id:view.root_id, task_id:view.task.task_id,
                    previous:view.cursor, event_id:String(BigInt(view.cursor)+1n), kind:'expert.delta', delta:'迟到内容' }
                source.dispatchEvent(new MessageEvent('task', {data: JSON.stringify(e)}))
            }""", user.get(chat).json())
            expect(page.get_by_test_id("answer")).to_have_count(0)
            expect(page.get_by_test_id("history").locator(".answer")).to_have_text(model.number)
            expect(page.get_by_test_id("dialogue")).not_to_contain_text("迟到内容")
        assert user.delete(chat).status_code == 204
        for page in [first, second]:
            stopped(page)
            expect(page.get_by_test_id("dialogue")).to_have_count(0)
        assert admin.execute("SELECT count(*) FROM checkpoint").fetchone() == (0,)
        removed = store.sweep(db)
        assert removed and not store.sweep(db)
        assert not store.client.list_objects_v2(Bucket=store.bucket)["KeyCount"]
        emit("PASS", turns=2, late_rendered=0, active_subscriptions=0, reclaimed=len(removed), objects=0)
        browser.close()


if __name__ == "__main__":
    check(sys.argv[1])
