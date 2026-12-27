"""Open real usage panels for a member and a workspace administrator."""

import sys
from pathlib import Path
from statistics import median
from time import perf_counter

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
OUT = HERE / ".runtime"
sys.path.insert(0, str(HERE.parent / "server"))
from charges import emit, exercise, members, request


def button(container, label):
    return container.get_by_role("button", name=label, exact=True)


def opened(browser, url, actor, errors, root=None):
    page = browser.new_page(viewport={"width": 1350, "height": 910})
    page.set_default_timeout(15000)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.context.add_cookies(
        [
            {"url": url, "name": name, "value": value, "httpOnly": True}
            for name, value in actor.cookies.items()
        ]
    )
    page.goto(url + ("/?task=" + root + "&view=task" if root else "/"))
    if root:
        expect(page.get_by_test_id("dialogue")).to_have_attribute("data-state", "done")
    button(page, "用量").click()
    panel = page.get_by_role("dialog")
    expect(panel.get_by_role("heading", name="模型用量", exact=True)).to_be_visible()
    return page, panel


def shot(page, panel, name):
    assert panel.locator(".agent-body").evaluate("(e)=>e.scrollWidth<=e.clientWidth")
    page.screenshot(path=OUT / f"{name}.png")


def member(browser, state, errors, root):
    page, panel = opened(browser, state.url, state.user, errors, root)
    expect(button(panel, "空间模型")).to_have_count(0)
    expect(panel).to_contain_text("第 2 次尝试")
    expect(panel).to_contain_text("发送前失败")
    shot(page, panel, "retry")
    button(panel, "关闭用量").click()
    cursor = request(state.user, "tasks/" + root)["cursor"]
    timings = {"first": [], "reopen": []}
    for _ in range(5):
        page.reload()
        expect(page.get_by_test_id("dialogue")).to_have_attribute("data-state", "done")
        for key, values in timings.items():
            start = perf_counter()
            with page.expect_response(lambda r: "/api/v1/usage?" in r.url) as result:
                button(page, "用量").click()
            assert result.value.status == 200 and result.value.headers["x-request-id"]
            expect(panel).to_contain_text("第 2 次尝试")
            values.append(round((perf_counter() - start) * 1000, 2))
            if key == "first" or len(values) < 5:
                button(panel, "关闭用量").click()
    assert request(state.user, "tasks/" + root)["cursor"] == cursor
    emit(
        "open",
        ms=timings,
        median_ms={k: median(samples) for k, samples in timings.items()},
        cursor=cursor,
    )
    button(panel, "正式任务").click()
    expect(panel).to_contain_text("3 次模型调用")
    expect(panel).to_contain_text("未报 1 次")
    assert not any(item["provider"] in panel.inner_text() for item in state.model.book)
    samples = []
    for _ in range(5):
        start = perf_counter()
        with page.expect_response(lambda r: "/api/v1/usage?" in r.url) as result:
            button(panel, "刷新用量").click()
        assert result.value.status == 200
        expect(panel).to_contain_text("3 次模型调用")
        samples.append(round((perf_counter() - start) * 1000, 2))
    emit("refresh", ms=samples, median_ms=median(samples), extra_http=0)
    shot(page, panel, "formal")
    button(panel, "试跑").click()
    expect(panel).to_contain_text("估算 1 次 · 15 词元")
    page.set_viewport_size({"width": 375, "height": 800})
    shot(page, panel, "trial")
    page.keyboard.press("Escape")
    expect(panel).to_be_hidden()
    page.close()


def admin(browser, state, errors):
    page, panel = opened(browser, state.url, state.owner, errors)
    button(panel, "空间模型").click()
    expect(panel).to_contain_text("3 次模型调用")
    button(panel, "请求对账").click()
    expect(panel.get_by_role("article")).to_have_count(3)
    shot(page, panel, "receipts")
    selected = state.model.book[0]
    panel.get_by_label("供应商请求号").fill(selected["provider"])
    button(panel, "查找").click()
    expect(panel.get_by_role("article")).to_have_count(1)
    expect(panel).to_contain_text(selected["client"])
    personal = next(
        w["workspace_id"]
        for w in request(state.owner, "auth/me")["workspaces"]
        if w["kind"] == "personal"
    )
    request(state.owner, "auth/workspace", {"workspace_id": personal})
    with page.expect_response(
        lambda r: "/api/v1/usage/shared/requests" in r.url
    ) as denied:
        button(panel, "刷新用量").click()
    assert denied.value.status == 403
    expect(panel).to_be_hidden()
    expect(page.get_by_text(selected["client"], exact=True)).to_have_count(0)
    emit("admin", filtered=1, stale_workspace=403, cleared=True)
    page.close()


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    with members() as state:
        root = exercise(state)
        errors = []
        with sync_playwright() as playwright, playwright.chromium.launch() as browser:
            member(browser, state, errors, root)
            admin(browser, state, errors)
        assert len(state.model.book) == 4 and not errors, errors
        emit("PASS", screenshots=4, extra_http=0, page_errors=0)
