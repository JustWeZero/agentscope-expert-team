"""P4 single query user review in an authenticated Chromium context."""
from statistics import median
from time import perf_counter

from entries import ROOT, business, execute, lab, members, publish, release, targets, warehouse
import sys
sys.path.insert(0, str(ROOT / "tests/P2-14/web"))
from management import click, emit, session
from playwright.sync_api import expect, sync_playwright

OUT = ROOT / ".runtime/m4-5bb2047"


def review(state, page, peer):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    click(page, "直接点名")
    picker = page.get_by_role("dialog", name="选择对话目标")
    picker.locator(".option").filter(has_text="库存核对").click()
    click(picker, "确定")
    page.get_by_label("消息", exact=True).fill('{"date":"2026-12-01"}')
    review = page.get_by_role("dialog", name="确认发送范围")
    times = []
    for n in range(6):
        start = perf_counter()
        click(page, "发送消息")
        expect(review).to_contain_text("stock_agent")
        times.append(round((perf_counter() - start)*1000, 2))
        assert not business(peer)
        if n != 5:
            click(review, "返回编辑")
    emit("G05-browser", first=times[0], repeat=times[1:], median=median(times[1:]), business=0)
    for text in ("不发送文件", "只读", "date", "warehouse-b", "核实"):
        expect(review).to_contain_text(text)
    assert peer.token not in review.inner_text()
    review.screenshot(path=OUT/"query.png")
    with page.expect_response(lambda r: r.url.endswith("/tasks") and r.request.method == "POST") as submitted:
        click(review, "确认发送")
    receipt = submitted.value.json()
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(1) as pool:
        pool.submit(execute, state, receipt).result()
    expect(page.get_by_text("单次运行已结束", exact=False)).to_be_visible(timeout=12000)
    expect(page.get_by_text("stock-B-2026-12-01", exact=False).first).to_be_visible()
    assert not page.get_by_role("button", name="远端取消").count()
    assert not page.get_by_role("textbox", name="消息", exact=True).count()
    assert not errors, errors
    assert [c["arguments"] for c in business(peer)] == [{"date": "2026-12-01"}]
    page.screenshot(path=OUT/"query-result.png")
    emit("G05-browser-result", root=receipt["root_id"], continuation=False, remote_cancel=False, calls=1)


if __name__ == "__main__":
    with members() as state, warehouse() as peer, targets(peer), sync_playwright() as pw:
        lab.dual.slot(state.admin)
        release(state.user, publish(state.user, peer))
        with pw.chromium.launch() as browser:
            review(state, session(state, browser, state.user), peer)
