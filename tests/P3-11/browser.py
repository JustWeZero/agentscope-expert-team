"""Search a completed root in Chromium using the P3-03 disposable browser lab."""

import sys
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch

from playwright.sync_api import expect

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "P3-03/web"))
import goals
from operations import button, response

goals.lab.OUT = HERE / ".runtime"


def exercise(page, url, owner, run, server, emit, out):
    page.set_viewport_size({"width": 1280, "height": 900})
    question = "核对甲仓本月的盘点记录"
    root = goals.send(page, question)["root_id"]
    run(root)
    expect(page.get_by_test_id("answer")).to_have_text("受控任务完成。", timeout=15000)
    second = goals.send(page, "将乙仓也列入对比")["root_id"]
    run(second)
    expect(page.get_by_test_id("answer")).to_have_text("受控任务完成。", timeout=15000)
    assert len(server.book) == 2
    dialog = page.get_by_role("dialog", name="搜索对话")
    field = dialog.get_by_role("searchbox")
    samples = []
    button(page, "搜索对话").click()
    expect(field).to_be_focused()
    for i in range(5):
        field.fill("本月" if i % 2 == 0 else "受控任务")
        start = perf_counter()
        with response(page, "POST", "/search") as req:
            field.press("Enter")
        result = req.value.json()
        assert req.value.status == 200 and [r["root_id"] for r in result["items"]] == (
            [root] if i % 2 == 0 else [second, root]
        )
        expect(dialog.get_by_role("listitem")).to_have_count(len(result["items"]))
        samples.append(round((perf_counter() - start) * 1000, 1))
    page.screenshot(path=out / "search.png")
    dialog.get_by_role("listitem").first.get_by_role("button").click()
    expect(page.get_by_test_id("question")).to_have_text(question)
    expect(page.get_by_test_id("answer")).to_have_text("受控任务完成。")
    assert page.url.endswith("?task=" + root + "&view=task")
    page.set_viewport_size({"width": 390, "height": 810})
    button(page, "打开菜单").click()
    button(page, "搜索对话").click()
    field.fill("受控任务")
    field.press("Enter")
    expect(dialog.get_by_role("listitem")).to_have_count(2)
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    page.screenshot(path=out / "phone.png")
    field.fill("内部回执")
    field.press("Enter")
    expect(dialog.get_by_role("status")).to_have_text("没有找到匹配的对话")
    field.press("Escape")
    expect(dialog).not_to_be_visible()
    assert len(server.book) == 2
    emit(
        "search",
        samples_ms=samples,
        median_ms=median(samples),
        exact_root=root,
        answer_hits=2,
        mobile_width=390,
        extra_model_calls=0,
    )


def edition(browser, url, account, dist, emit, label):
    from operations import edition as baseline

    return baseline(browser, url, account, dist, emit, "ed55b64")


if __name__ == "__main__":
    with (
        patch.object(goals, "exercise", exercise),
        patch.object(goals, "edition", edition),
    ):
        goals.main(*sys.argv[1:])
