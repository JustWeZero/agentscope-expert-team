"""PI-07. Task-scoped Chromium result reads, structured projections and revocation."""

import sys
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from statistics import median
from time import perf_counter
from types import SimpleNamespace
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "batch"))
from results_lab import SENTINEL, SCOPE, disclose, emit, install, persist, revoke, scoped, session

sys.path.insert(0, str(HERE.parent / "P1-23"))
from tool_web import login


def button(page, text):
    return page.get_by_role("button", name=text, exact=True)


def fixed_files(admin, db, root):
    calls = admin.execute(
        """SELECT x.task_id,x.call_id FROM tool_call x JOIN task t USING(scope_id,task_id)
           WHERE t.root_id=%s ORDER BY step_no""", (root,)
    ).fetchall()
    assert len(calls) == 2
    data = "一\n甲\n三\n四\n五\n六\n七\n甲\n".encode()
    files = [{"path": "清单/附件.txt", "bytes": len(data), "sha256": sha256(data).hexdigest()}]
    with scoped(db, SCOPE):
        for (task, call), name, value in zip(calls, ["file_list", "file_search"],
                                             [{"files": files}, {"matches": [2, 8], "has_more": False}], strict=True):
            persist(SimpleNamespace(db=db, key=(1, task, 1)), SimpleNamespace(id=call, name=name),
                    disclose({"value": value | {"password": SENTINEL}}, public=True))


def screenshot(page, out, name):
    for suffix, width, height in [("", 1366, 950), ("-narrow", 390, 844)]:
        page.set_viewport_size({"width": width, "height": height})
        if name == "tail" and suffix:
            with page.expect_response("**/results/**") as reread:
                button(page, "读取尾段").click()
            assert reread.value.status == 200
            expect(button(page, "读取尾段")).to_be_enabled()
        if name == "files":
            page.locator("details[open] pre").last.scroll_into_view_if_needed()
        if name == "failure":
            page.locator('li[data-kind="tool.finished"]').last.scroll_into_view_if_needed()
        assert page.evaluate("document.querySelector('.scroll').scrollWidth <= document.querySelector('.scroll').clientWidth")
        page.screenshot(path=out / f"{name}{suffix}.png", animations="disabled")
    page.set_viewport_size({"width": 1366, "height": 950})


def verify(name):
    out = HERE / ".runtime" / name
    out.mkdir(parents=True)
    with session() as (url, credentials, user, admin, _store, db, model, run), sync_playwright() as pw:
        for text, fixture in [("本次任务可用哪些文件？", fixed_files), ("核对日志并汇报错误。", install)]:
            sent = user.post("tasks", headers={"Idempotency-Key": uuid4().hex}, json={
                "command": "submit", "message": text, "resource_id": str(model.expert.resource_id),
                "version": model.expert.version,
            })
            assert sent.status_code == 200
            root = sent.json()["root_id"]
            with ThreadPoolExecutor(1) as worker:
                worker.submit(run).result()
            fixture(admin, db, root)
        browser = pw.chromium.launch()
        page = login(browser, url, credentials)
        emit("browser", chromium=browser.version, projections="seeded on two completed tasks")
        button(page, "本次任务可用哪些文件？").click()
        expect(page.get_by_text("清单/附件.txt", exact=True)).to_be_visible()
        expect(page.get_by_text("2、8", exact=True)).to_be_visible()
        page.get_by_text("结构化结果", exact=True).last.click()
        expect(page.locator("details[open] pre").last).to_contain_text("matches")
        assert SENTINEL not in page.content()
        screenshot(page, out, "files")
        button(page, "核对日志并汇报错误。").click()
        expect(page.get_by_text("模型仅收到截取的片段", exact=True)).to_be_visible()
        expect(page.get_by_text("执行详情", exact=True)).to_be_visible()
        failed = page.locator('li[data-kind="tool.finished"]').last
        expect(failed).to_contain_text("调用失败")
        expect(failed).not_to_contain_text("工具已返回")
        assert SENTINEL not in page.content()
        screenshot(page, out, "failure")

        def read(label, expected=200):
            started = perf_counter()
            with page.expect_response("**/results/**") as segment:
                button(page, label).click()
            response = segment.value
            assert response.status == expected and SENTINEL not in response.text()
            if expected == 200:
                data = response.json()
                expect(page.get_by_test_id("result-segment")).to_have_text(data["text"])
                assert data["version"] == 1
                elapsed = 1000 * (perf_counter() - started)
                emit("read", offset=data["offset"], total=data["total"], chars=len(data["text"]),
                     request_id=response.headers["x-request-id"], ms=round(elapsed, 2))
                return data, elapsed
            return response

        assert read("读取开头")[0]["offset"] == 0
        assert read("下一段")[0]["offset"] == 4096
        assert read("上一段")[0]["offset"] == 0
        page.get_by_label("起始字符").fill("400")
        assert read("定位")[0]["offset"] == 399
        samples = []
        for _ in range(5):
            tail, ms = read("读取尾段")
            samples.append(ms)
            assert tail["text"].endswith("受控尾段-2873") and not tail["has_more"]
        assert page.get_by_test_id("result-segment").evaluate("el => el.scrollHeight - el.scrollTop <= el.clientHeight + 2")
        screenshot(page, out, "tail")
        revoke(admin)
        denied = read("读取开头", 404)
        expect(page.get_by_role("alert")).to_contain_text("已清除")
        expect(page.get_by_test_id("result-segment")).to_have_count(0)
        expect(button(page, "读取尾段")).to_have_count(0)
        assert all(text not in page.content() for text in ("受控尾段-2873", "只读日志记录", SENTINEL))
        screenshot(page, out, "revoked")
        page.reload()
        expect(page.get_by_test_id("answer")).to_be_visible()
        expect(button(page, "读取尾段")).to_have_count(0)
        assert SENTINEL not in page.content()
        emit("PASS", tail_p50_ms=round(median(samples), 2), status=denied.status,
             request_id=denied.headers["x-request-id"], segments_after_revoke=0, leaked=False)
        browser.close()


if __name__ == "__main__":
    verify(sys.argv[1])
