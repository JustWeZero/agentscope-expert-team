"""X29-01. Restart the API and a browser, then answer two delegated questions from home."""

import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from time import monotonic, perf_counter, sleep

import httpx
from playwright.sync_api import expect, sync_playwright
from scenario07 import ROOT, drive, emit, members, pair, reply, request, rows, setup

OUT = ROOT / ".runtime/P3-07/browser"


@contextmanager
def api():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.api:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--no-access-log",
            "--log-level",
            "warning",
        ],
        cwd=ROOT,
    )
    try:
        end = monotonic() + 20
        while True:
            try:
                if httpx.get(url, trust_env=False).status_code == 200:
                    break
            except httpx.ConnectError:
                pass
            assert proc.poll() is None and monotonic() < end
            sleep(0.1)
        yield url, proc.pid
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def sign_in(browser, url, person):
    page = browser.new_page()
    page.set_viewport_size({"width": 1280, "height": 1000})
    page.set_default_timeout(15000)
    page.goto(url)
    for field in ("email", "password"):
        page.get_by_test_id(field).fill(person[field])
    page.get_by_test_id("submit").click()
    button(page, "切换工作空间").click()
    expect(page.get_by_test_id("space-public")).to_be_visible()
    button(page, "关闭空间选择").click()
    return page


def button(scope, name):
    return scope.get_by_role("button", name=name, exact=True)


def locate(page, q):
    button(page, "待补充信息").click()
    inbox = page.get_by_role("dialog", name="待补充信息")
    entry = inbox.get_by_role("button").filter(has_text=q["text"])
    expect(entry).to_contain_text(q["expert"])
    if q["text"].startswith("请确认乙"):
        inbox.screenshot(path=OUT / "inbox.png")
    entry.click()
    field = page.get_by_label(q["text"], exact=True)
    expect(field).to_be_focused()
    return field


def send(page, q, answer):
    field = locate(page, q)
    form = page.get_by_test_id("reply-form").filter(has_text=q["text"])
    if q["text"].startswith("请确认乙"):
        field.fill("按箱计数")
        with page.expect_response("**/guides") as queued:
            button(form, "仅追加指令").click()
        assert queued.value.status == 200 and queued.value.json()["state"] == "queued"
        expect(form).to_contain_text("指令已排队")
        expect(page.get_by_test_id("pending-count")).to_have_text("2")
        form.screenshot(path=OUT / "guide.png")
    field.fill(answer)
    start = perf_counter()
    with page.expect_response("**/replies") as sent:
        button(form, "提交回复").click()
    assert sent.value.status == 200 and sent.value.request.post_data_json == reply(
        q, answer
    )
    expect(form).to_have_count(0)
    return round((perf_counter() - start) * 1000, 2)


def exercise(state):
    setup(state)
    root, a, b = pair(state)
    actor = state.accounts["member"]
    with sync_playwright() as pw, ThreadPoolExecutor(1) as pool:
        with api() as (url, before), pw.chromium.launch() as first:
            page = sign_in(first, url, actor)
            expect(page.get_by_test_id("pending-count")).to_have_text("2")
            page.get_by_role("button", name="切换工作空间", exact=True).click()
            page.get_by_test_id("space-personal").click()
            expect(page.get_by_test_id("space-personal")).to_have_attribute(
                "aria-pressed", "true"
            )
            expect(page.get_by_test_id("pending-count")).to_have_count(0)
            page.context.close()
        with api() as (url, after), pw.chromium.launch() as browser:
            assert after != before
            page = sign_in(browser, url, actor)
            expect(page.get_by_test_id("space-personal")).to_have_attribute(
                "aria-pressed", "true"
            )
            button(page, "待补充信息").click()
            expect(page.get_by_role("dialog")).to_contain_text("暂无需要你回答的问题")
            button(page, "关闭待答列表").click()
            page.get_by_role("button", name="切换工作空间", exact=True).click()
            page.get_by_test_id("space-public").click()
            expect(page.get_by_test_id("pending-count")).to_have_text("2")
            assert page.url == url + "/"
            timings = []
            for q, answer in ((b, "乙仓十六箱"), (a, "甲仓八箱")):
                timings.append(send(page, q, answer))
                msg = pool.submit(
                    drive, state, root, answer + "已登记", resumed=True
                ).result()
                assert msg.task_id == q["task_id"] and msg.attempt_no == q["attempt_no"]
                wire = str(state.model.book)
                assert len(state.model.book) == 1 and answer in wire
                assert ("按箱计数" in wire) == (q == b)
                if q == b:
                    assert rows(state, root)[1][1] == "waiting"
                    pool.submit(
                        drive, state, root, {"action": "wait"}, "waiting", epoch=2
                    ).result()
                    expect(page.get_by_test_id("pending-count")).to_have_text("1")
                else:
                    pool.submit(drive, state, root, "两仓共二十四箱", epoch=3).result()
            expect(page.get_by_test_id("answer")).to_have_text(
                "两仓共二十四箱", timeout=15000
            )
            expect(page.get_by_test_id("pending-count")).to_have_count(0)
            assert not request(state.user, "questions")["questions"]
            answer_counts = state.admin.execute(
                """SELECT count(*) FROM event e JOIN task t USING(scope_id,task_id)
                  WHERE t.root_id=%s AND e.kind='question.resumed' GROUP BY e.task_id ORDER BY e.task_id""",
                (int(root),),
            ).fetchall()
            assert answer_counts == [(1,), (1,)]
            page.screenshot(path=OUT / "done.png")
            emit(
                "reverse_restart",
                browser=browser.version,
                new_api_process=True,
                other_space_count=0,
                reply_ms=timings,
                order=["乙仓", "甲仓"],
                resumptions=[1, 1],
                guidance_isolated=True,
            )


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    with members() as state:
        exercise(state)
    emit("summary", status="PASS")
