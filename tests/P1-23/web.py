"""X09. Real Web clients and ASGI app with waiting and pending-write fixtures."""

import os
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from observe import compare, connected, cut, observe, restored, stopped, streams
from timing import button, credentials, lab, prepare, sign_in
from onsite import screenshot

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "server"))
from fixtures import pending, seed

HEADERS = {"X-Requested-With": "aet-web"}


def submit(page, message):
    page.get_by_test_id("message").fill(message)
    with page.expect_response("**/api/v1/tasks") as response:
        page.get_by_test_id("send").click()
    assert response.value.status == 200
    receipt = response.value.json()
    expect(page.get_by_test_id("question")).to_have_text(message)
    connected(page, "tasks/" + receipt["root_id"])
    return receipt, response.value.request


def again(page, request, code):
    key = request.headers["idempotency-key"]
    response = page.request.post(request.url, data=request.post_data_json, headers=HEADERS | {"Idempotency-Key": key})
    assert response.status == code
    return response


def reply(page, question, answer):
    page.get_by_label(question["text"], exact=True).fill(answer)
    with page.expect_response("**/replies") as posted:
        button(page, "提交回复").click()
    assert posted.value.status == 200, posted.value.status
    sent = posted.value.request
    expected = {k: question[k] for k in ("root_id", "task_id", "attempt_no", "revision_no", "question_id", "wait_version")}
    assert sent.post_data_json == dict(expected, answer=answer, command="reply")
    assert again(page, sent, 200).json() == posted.value.json()
    expect(page.get_by_test_id("reply-form")).to_have_count(0)
    expect(page.get_by_test_id("dialogue")).to_have_attribute("data-state", "active")
    return sent


def verify(name):
    out = lab.OUT / name
    out.mkdir(parents=True)
    with (
        patch.dict(os.environ, TASK_ADMISSION_OPEN="1"),
        lab.environment(name) as (url, db, key, emit),
        lab.client(url) as owner,
        sync_playwright() as pw,
    ):
        api = url + "/api/v1/"
        member = credentials("member")
        prepare(db, owner, url, key, credentials("staff"), member)
        browser = pw.chromium.launch()
        first = sign_in(browser, url, member)
        observe(first)
        first.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=url)
        title = "请核对这周收到的材料"
        receipt, original = submit(first, title)
        task = "tasks/" + receipt["root_id"]
        chat = "conversations/" + receipt["conversation_id"]
        original_url = first.url
        second = sign_in(browser, url, member)
        observe(second)
        emit("browser", chromium=browser.version, independent_contexts=2, queue_fixture=True)
        q1, q2 = "需要核对哪一批材料？", "需要按哪个日期汇总？"
        inserted = []

        def between(route):
            before = route.fetch()
            assert before.status == 200 and before.json()["state"] == "active"
            inserted.append(seed(db, receipt["root_id"], q1))
            route.fulfill(response=before)

        second.route(api + chat, between, times=1)
        button(second, title).click()
        for page, path in [(first, task), (second, chat)]:
            expect(page.get_by_test_id("waiting")).to_contain_text("补充信息")
            connected(page, path)
            snapshot = page.request.get(api + path).json()
            assert compare(page, snapshot)
            assert snapshot["questions"][0]["question_id"] == inserted[0]
            assert page.evaluate("frames.some(e => e.kind === 'question.waiting')")
        emit("between_snapshot_and_stream", task=streams(first), chat=streams(second), activity=compare(second, snapshot))
        second.reload()
        expect(second.get_by_label(q1, exact=True)).to_be_visible()
        button(first, "新对话").click()
        later, _ = submit(first, "汇总待复核的单据")
        later_id = later["root_id"]
        seed(db, later_id, q2)
        expect(first.get_by_label(q2, exact=True)).to_be_visible()
        first.reload()
        expect(first.get_by_test_id("pending-count")).to_have_text("2")
        observe(first)
        button(first, "新对话").click()
        button(first, "待补充信息").click()
        modal = first.get_by_role("dialog")
        expect(modal).to_contain_text(q1)
        expect(modal).to_contain_text(q2)
        assert owner.get("questions").json() == {"questions": []}
        screenshot(first, out, "inbox")
        questions = {q["text"]: q for q in first.request.get(api + "questions").json()["questions"]}
        modal.get_by_text(q2, exact=False).click()
        expect(first.get_by_label(q2, exact=True)).to_be_focused()
        expect(first.get_by_test_id("question")).to_be_in_viewport()
        expect(first.get_by_test_id("tool-toggle")).to_be_in_viewport()
        screenshot(first, out, "waiting")
        reply(first, questions[q2], "按到货日期汇总。")
        expect(first.get_by_test_id("pending-count")).to_have_text("1")
        button(first, "待补充信息").click()
        modal.get_by_text(q1, exact=False).click()
        expect(first.get_by_label(q1, exact=True)).to_be_focused()
        connected(first, chat)
        observe(second)
        button(second, title).click()
        connected(second, chat)
        saved = cut(second)
        sent = reply(first, questions[q1], "第一批。")
        restored(second, saved)
        expect(second.get_by_test_id("reply-form")).to_have_count(0)
        current = first.request.get(api + chat).json()
        for page in (first, second):
            expect(page.get_by_test_id("pending-count")).to_have_count(0)
            assert compare(page, current)
            expect(page.get_by_test_id("answer")).to_have_count(0)
        assert db.execute("SELECT count(*) FROM outbox WHERE consumed_at IS NULL AND action='dispatch'").fetchone() == (2,)
        emit("reverse", answered=[later_id, receipt["root_id"]], dispatches=2, matching_receipts=2,
             offline=streams(second), snapshot=current["cursor"], duplicate_rendered=0)

        ref = pending(db, receipt["root_id"])
        row = first.locator(".recent-row").filter(has_text=title)
        button(row, "对话操作").click()
        button(first, "删除").click()
        expect(modal).to_contain_text("1 笔未决写入")
        expect(modal).to_contain_text("不会撤销远端操作")
        button(first, "复制核实标识").click()
        expect(modal).to_contain_text("已复制核实标识")
        assert first.evaluate("navigator.clipboard.readText()") == ref
        screenshot(first, out, "delete")
        pending(db, receipt["root_id"], queryable=False)
        seed(db, receipt["root_id"], version=2)
        late = first.request.get(api + chat).json()["questions"][0]
        with first.expect_response(lambda r: r.status == 204 and r.request.method == "DELETE") as deletion:
            button(first, "确认删除").click()
        for page in (first, second):
            expect(page.get_by_test_id("dialogue")).to_have_count(0)
            expect(button(page, title)).to_have_count(0)
            expect(page.get_by_test_id("pending-count")).to_have_count(0)
            stopped(page)
        assert db.execute("SELECT count(*),count(query_ref) FROM verification").fetchone() == (2, 1)
        assert again(first, sent, 404).status == again(first, original, 404).status
        late_body = {k: v for k, v in late.items() if k not in ("recipient_id", "text")}
        late_response = first.request.post(api + task + "/replies",
            data=dict(late_body, command="reply", answer="迟到的补充"),
            headers=HEADERS | {"Idempotency-Key": uuid4().hex})
        assert late_response.status == 404
        for path in (chat, task, chat + "/events", task + "/events"):
            assert first.request.get(api + path).status == 404
        second.goto(original_url)
        expect(second.get_by_role("alert")).to_contain_text("找不到")
        expect(second.get_by_test_id("dialogue")).to_have_count(0)
        emit("delete", request_id=deletion.value.headers["x-request-id"], preview=1, copied=True, retained=2,
             queryable=1, active_subscriptions=0, old_link=404, replay=[404, 404], late_reply=late_response.status)

        button(first, "汇总待复核的单据").click()
        connected(first, "conversations/" + later["conversation_id"])
        seed(db, later_id, "需要补充复核意见吗？", version=2)
        expect(first.get_by_test_id("reply-form")).to_have_count(1)
        first.get_by_test_id("reply-form").locator("textarea").fill("未提交的私有内容")
        user = first.request.get(api + "auth/me").json()
        receipt_key = ".".join(["aet.receipt", user["org_id"], user["principal_id"], user["workspace_id"]])
        first.evaluate("key => sessionStorage.setItem(key, JSON.stringify({command:'reply', key:crypto.randomUUID()}))",
                       receipt_key)
        assert first.request.post(api + "auth/logout", data={}, headers=HEADERS).status == 204
        expect(first.get_by_test_id("login")).to_be_visible(timeout=15000)
        stopped(first)
        assert first.evaluate("resets.includes('access_lost')")
        assert not first.evaluate("Object.keys(sessionStorage).some(k=>k.startsWith('aet.receipt.'))")
        assert "未提交" not in first.locator("body").inner_text()
        emit("revoked", reset="access_lost", active_subscriptions=0, cached_receipts=0, drafts=0)
        browser.close()


if __name__ == "__main__":
    verify(sys.argv[1])
