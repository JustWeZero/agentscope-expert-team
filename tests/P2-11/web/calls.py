"""PI-08. Replay actual tool frames into an open graph, then inspect the final artifact."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "P1-23"))
import tool_web as web


def button(page, name):
    return page.get_by_role("button", name=name, exact=True)


def picture(page, out, name):
    page.screenshot(path=out / (name + ".png"), animations="disabled")


def graph(page, first=False):
    modal = page.locator("dialog.task-view")
    with page.expect_response("**/graph") as response:
        if first:
            button(page, "查看关系").click()
        else:
            button(modal, "刷新任务").click()
    assert response.value.status == 200, response.value.text()
    view = response.value.json()
    [node] = view["nodes"]
    [attempt] = node["attempts"]
    tools = sorted(attempt["tools"], key=lambda item: item["step_no"])
    assert [item["name"] for item in tools] == ["read_record"] * 2, tools
    assert [item["step_no"] for item in tools] == [2, 4]
    assert len({item["call_id"] for item in tools}) == 2
    assert all(
        item["state"] == "done" and item["started_at"] and item["finished_at"]
        for item in tools
    )
    finished = [row for row in view["recent"] if row["kind"] == "tool.finished"]
    assert {item["event_id"] for item in tools} == {row["event_id"] for row in finished}
    expect(modal.locator(".task-side details[data-call]")).to_have_count(2)
    expect(modal.locator(".diagram .node")).to_have_count(1)
    return modal, attempt, tools


def run(name):
    out = HERE / ".runtime" / name
    out.mkdir(parents=True)
    with (
        web.session() as (url, credentials, user, admin, _store, _db, model, execute),
        ThreadPoolExecutor(1) as threads,
        sync_playwright() as play,
        play.chromium.launch() as browser,
    ):
        page = web.login(browser, url, credentials)
        receipt = web.submit(page, "请两次读取同一记录，核对后只给出八位编号。")
        path = "tasks/" + receipt["root_id"]
        web.connected(page, path)
        model.finish_gate.clear()
        job = threads.submit(execute)
        try:
            while not model.waiting.wait(0.2):
                if job.done():
                    job.result()
                    raise AssertionError("未等到第二轮工具调用")
            snapshot = user.get(path).json()
            assert snapshot["state"] == "active" and not snapshot["answer"]
            modal, attempt, tools = graph(page, True)
            assert attempt["state"] == "running"
            web.replay(page, snapshot)
            expect(page.get_by_test_id("task-cards")).to_have_count(1)
            expect(modal.locator(".task-side details[data-call]")).to_have_count(2)
            for entry in modal.locator(".task-side details[data-call] summary").all():
                entry.click()
            picture(page, out, "calls")
        finally:
            model.finish_gate.set()
        job.result(timeout=40)
        expect(page.get_by_test_id("answer")).to_have_text(model.number, timeout=15000)
        expect(page.get_by_test_id("answer")).to_have_count(1)
        page.reload()
        expect(page.get_by_test_id("answer")).to_have_text(model.number)
        modal, final, saved = graph(page, True)
        assert final["state"] == "done" and tools == saved
        final_event = next(
            row
            for row in user.get(path + "/graph").json()["recent"]
            if row["kind"] == "task.done"
        )
        ref = next(
            item for item in final["results"] if item["ref"] == final_event["event_id"]
        )
        button(modal, "成果 #" + ref["ref"] + " · 版本 " + str(ref["version"])).click()
        details = page.locator("dialog.graph-preview[open]")
        expect(details).to_contain_text(model.number)
        picture(page, out, "answer")
        assert len(model.book) == 3
        assert admin.execute(
            "SELECT count(*),count(DISTINCT lease_epoch) FROM model_call"
        ).fetchone() == (3, 1)
        record = {
            "case": "PASS",
            "chromium": browser.version,
            "calls": tools,
            "model_http": 3,
            "lease_count": 1,
            "artifacts": len(final["results"]),
            "final_event": ref["ref"],
            "duplicate_calls": 0,
            "answers": 1,
            "before_done": 0,
        }
        (out / "calls.jsonl").write_text(
            json.dumps(record, ensure_ascii=False) + "\n", encoding="utf8"
        )
        print("PASS", flush=True)
        page.close()


if __name__ == "__main__":
    run(sys.argv[1])
