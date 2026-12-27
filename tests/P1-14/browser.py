"""Drive the shipped Vue bundle, inspect SSE and reconcile every generation."""

import argparse
import json
import os
import sys
from pathlib import Path
from statistics import median

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "P1-13"))
from lab13 import emit, lab

from deploy.dev.first_run import background

MEASURE = """() => {
  const clock = performance.now.bind(performance)
  const data = window.samples = {start: clock()}
  function observe() {
    for (const key of ['message','question','progress','answer','cancel']) {
      const el=document.querySelector('[data-testid="' + key + '"]')
      if (el?.checkVisibility() && !el.disabled && !data[key]) data[key]=clock()
    }
    if (document.querySelector('[data-state="cancelled"]') && !data.cancelled) data.cancelled=clock()
    requestAnimationFrame(observe)
  }
  document.addEventListener('click', event => {
    if (event.target.closest('[data-testid="send"]')) {
      Object.keys(data).forEach(k=>delete data[k])
      data.start=clock()
    }
    if (event.target.closest('[data-testid="cancel"]')) data.cancelClick=clock()
  },true)
  requestAnimationFrame(observe)
}"""


def login(page, base, account):
    page.goto(base)
    for field, value in account.items():
        page.get_by_test_id(field).fill(value)
    page.get_by_test_id("submit").click()
    expect(page.get_by_test_id("home")).to_be_visible()


def count(admin):
    return admin.execute("SELECT count(*) FROM model_call").fetchone()[0]


def run(mode, n):
    dist = Path(os.environ["AET_WEB_DIST"]).resolve(strict=True)
    assert (dist / "index.html").exists()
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
        base = api.split("api/v1")[0]
        if server:
            server.parts = ("西湖", "位于浙江省", "杭州市。")
            server.text = "".join(server.parts)
        browser = pw.chromium.launch()
        emit("browser", version=browser.version, mode=mode)
        context = browser.new_context(viewport={"width": 1366, "height": 850})
        context.add_init_script("(" + MEASURE + ")()")
        network = []
        errors = []
        frames = []

        def observe(page):
            page.on("pageerror", lambda err: errors.append(type(err).__name__))
            page.on(
                "response",
                lambda response: (
                    network.append(
                        [
                            response.request.method,
                            response.url.removeprefix(base),
                            response.status,
                            response.headers.get("x-request-id"),
                        ]
                    )
                    if response.url.startswith(api)
                    else None
                ),
            )
            session = context.new_cdp_session(page)
            session.send("Network.enable")

            def sse(frame):
                data = json.loads(frame["data"])
                frames.append(
                    [
                        frame["eventName"],
                        data.get("event_id"),
                        data.get("previous"),
                        data.get("kind"),
                        len(data.get("delta") or ""),
                        frame["timestamp"],
                    ]
                )

            session.on("Network.eventSourceMessageReceived", sse)
            return page

        page = observe(context.new_page())
        login(page, base, accounts["owner"])
        if mode == "controlled":
            page.evaluate("""() => {
              window.EventSource=class extends EventSource {
                constructor(...args){super(...args); window.currentStream=this}
              }
            }""")

        def unavailable(route):
            route.fulfill(
                status=503,
                json={
                    "error": {
                        "code": "unavailable",
                        "message": "服务暂不可用，请稍后重试。",
                    }
                },
            )

        def capture(page, name):
            if mode == "deterministic":
                return
            output = Path(os.environ.get("AET_TEST_SCREENSHOTS", HERE))
            page.screenshot(path=output / f"{mode}-{name}.png", animations="disabled")

        def submit(page, message):
            page.get_by_test_id("message").fill(message)
            with page.expect_response(api + "tasks", timeout=15000) as pending:
                page.get_by_test_id("send").click()
            assert pending.value.status == 200, pending.value.status
            receipt = pending.value.json()
            page.wait_for_url(base + "?task=" + receipt["root_id"])
            return receipt

        def completed(page):
            expect(page.get_by_test_id("answer")).to_be_visible(timeout=120000)
            page.wait_for_function("samples.answer")
            return page.get_by_test_id("answer").inner_text()

        def timing(page):
            return page.evaluate("samples")

        def audit(root, state):
            tasks = admin.execute(
                """SELECT t.state,m.mode,m.outcome,m.request_id,m.provider_request_id,m.generation_id,m.input_tokens,m.output_tokens,
                (SELECT count(*) FROM event e WHERE e.task_id=t.task_id AND e.kind='task.done'),
                (SELECT count(*) FROM checkpoint c WHERE c.task_id=t.task_id),
                (SELECT count(*) FROM event e WHERE e.task_id=t.task_id AND e.kind='expert.delta')
                FROM task t JOIN model_call m USING(scope_id,task_id,attempt_no) WHERE root_id=%s""",
                (int(root),),
            ).fetchall()
            emit("audit", root=root, rows=tasks, expected=state)
            assert len(tasks) == 1
            row = tasks[0]
            assert (
                row[:2] == (state, mode) and row[-3:-1] == (int(state == "done"),) * 2
            )
            if state == "done":
                assert row[2] == "completed" and row[-1] >= 1
            else:
                assert row[2] in ("execution_revoked", "cancelled", "callback_failed")

        expect(page.get_by_label("选择预置专家")).to_have_value(str(expert.resource_id))
        capture(page, "new")
        assert page.locator(".conversation").bounding_box()["width"] > 1000
        times = []
        for i in range(n):
            if server:
                server.delay = 1.2 if not i else 0.37
            if i:
                page.get_by_role("button", name="新对话", exact=True).click()
            receipt = submit(page, "请用两句话介绍杭州西湖的位置和风景。")
            root = receipt["root_id"]
            url = page.url
            if mode != "deterministic":
                expect(page.get_by_test_id("progress")).to_be_visible(timeout=100000)
            if not i:
                capture(page, "progress")
                if mode == "controlled":
                    page.route(api + "tasks/" + root, unavailable, times=1)
                    page.evaluate("""() => {
                        currentStream.close()
                        currentStream.dispatchEvent(new Event('error'))
                    }""")
            answer = completed(page)
            sample = timing(page)
            if mode == "deterministic":
                assert answer == "确定性响应"
            else:
                assert sample["start"] < sample["progress"] < sample["answer"]
            if mode == "controlled":
                assert answer == server.text
                if not i:
                    streams = [r[1] for r in network if "/stream?" in r[1]]
                    assert len(streams) >= 2 and streams[0] != streams[1]
                    emit("reconnect", streams=streams, snapshot_503=1)
            assert answer and count(admin) == i + 1
            if not i:
                capture(page, "answer")
            page.reload()
            assert completed(page) == answer
            refreshed = timing(page)
            page.close()
            page = observe(context.new_page())
            page.goto(url)
            assert completed(page) == answer and count(admin) == i + 1
            reopened = timing(page)
            times.append(
                [
                    sample["progress"] - sample["start"]
                    if "progress" in sample
                    else None,
                    sample["answer"] - sample["start"],
                    refreshed["answer"] - refreshed["start"],
                    reopened["answer"] - reopened["start"],
                ]
            )
            emit(
                "interaction",
                root=root,
                trial=i,
                ms=times[-1],
                timeline=sample,
                refresh=refreshed,
                reopen=reopened,
                additional_calls=0,
                answer=answer,
            )
            audit(root, "done")
        if mode != "deterministic":
            assert any(x[3] == "expert.delta" and x[4] > 0 for x in frames)
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        expect(page.get_by_test_id("answer")).to_be_in_viewport()
        assert page.get_by_test_id("message").bounding_box()["y"] > 500
        capture(page, "narrow")
        page.set_viewport_size({"width": 1366, "height": 850})
        if mode != "deterministic":
            page.get_by_role("button", name="新对话", exact=True).click()
            if server:
                server.delay = 1.0
            stopped = submit(page, "请分 20 条介绍杭州西湖周边的景点，每条写一句话。")
            expect(page.get_by_test_id("progress")).to_be_visible(timeout=100000)
            page.get_by_test_id("cancel").click()
            page.wait_for_function("samples.cancelled")
            cancel = timing(page)
            emit(
                "cancel",
                ms=cancel["cancelled"] - cancel["cancelClick"],
                timeline=cancel,
            )
            page.wait_for_timeout(2200)
            expect(page.get_by_test_id("answer")).to_have_count(0)
            capture(page, "cancelled")
            page.reload()
            expect(page.locator('[data-state="cancelled"]')).to_be_visible()
            assert count(admin) == n + 1
            audit(stopped["root_id"], "cancelled")
        other = browser.new_page()
        login(other, base, accounts["member"])
        other.goto(url)
        expect(other.get_by_role("alert")).to_contain_text("找不到任务")
        assert answer not in other.locator("body").inner_text()
        emit("other_denied", status=other.request.get(api + "tasks/" + root).status)
        assert other.request.get(api + "tasks/" + root).status == 404
        if mode == "controlled":
            assert len(server.book) == n + 1
            page.get_by_role("button", name="新对话", exact=True).click()
            receipts = []

            def lose_receipt(route):
                response = route.fetch(max_retries=0)
                assert response.status == 200
                receipts.append(response.json()["root_id"])
                unavailable(route)

            page.route(api + "tasks", lose_receipt, times=1)
            page.route(
                api + "task-receipts?command=submit", lambda r: r.abort(), times=1
            )
            page.get_by_test_id("message").fill("发送回执丢失后刷新")
            page.get_by_test_id("send").click()
            expect(page.get_by_role("alert")).to_contain_text("查询收据")
            page.reload()
            page.wait_for_url(base + "?task=" + receipts[0])
            assert completed(page) == server.text and len(server.book) == n + 2
            audit(receipts[0], "done")
            emit(
                "receipt_recovered", root=receipts[0], extra_posts=0, submit_status=503
            )
            previous = observe(context.new_page())
            previous.goto(url)
            assert completed(previous) == answer
            hidden = submit(page, "撤权后应清空当前内容")
            expect(page.get_by_test_id("progress")).to_be_visible(timeout=50000)
            admin.execute("UPDATE membership SET enabled=false WHERE scope_id=1")
            page.wait_for_function("!document.querySelector('[data-testid=dialogue]')")
            previous.bring_to_front()
            expect(previous.get_by_test_id("dialogue")).to_have_count(0, timeout=20000)
            assert "撤权后应清空当前内容" not in page.locator("body").inner_text()
            emit("revoked", root=hidden["root_id"], cleared=True, previous_cleared=True)
        emit("network", requests=network, sse=frames, errors=errors)
        assert not errors
        emit(
            "summary",
            ms_medians=[
                median(column) if None not in column else None
                for column in zip(*times, strict=True)
            ],
            rounds=n,
        )
        browser.close()
    emit("PASS", mode=mode, shutdown=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["deterministic", "controlled", "live"])
    parser.add_argument("--rounds", type=int, default=5)
    opts = parser.parse_args()
    run(opts.mode, 1 if opts.mode == "live" else opts.rounds)
