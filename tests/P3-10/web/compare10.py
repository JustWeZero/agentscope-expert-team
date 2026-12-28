"""Compare time to read a delivered artifact and validate no-result and condition gaps."""

import sys
from pathlib import Path
from statistics import median

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tests/P3-07"))
from browser07 import api, button, sign_in
from scenario07 import (
    delegate,
    drive,
    emit,
    lab,
    members,
    release,
    request,
    step,
    submit,
)

OUT = ROOT / ".runtime/P3-10/web"


def cases(state):
    lab.dual.slot(state.admin)
    aid, _ = release(state, "盘点专员", kind="native")
    ref = {"origin": "personal", "id": aid, "version": 1}
    steps = [{"key": k, "candidate": ref} for k in ("甲仓", "乙仓")]
    _, rid = release(
        state,
        "盘点主管",
        kind="supervisor",
        candidates=[ref],
        team={"steps": steps, "common_conditions": ["盘点日"]},
    )
    state.team = {"mode": "supervisor", "resource_id": rid, "version": 1}
    empty, _ = submit(state, state.team)
    drive(state, empty, {"action": "partial"})
    view = request(state.user, "tasks/" + empty)
    assert view["state"] == "failed" and view["failed"] and not view["partial"]
    assert (
        not view["final_result_ref"]
        and not view["sources"]
        and len(view["unmet_requirements"]) == 2
    )
    root = delegate(
        state,
        step("甲仓", ref, inputs={"盘点日": "周一"}),
        step("乙仓", ref, inputs={"盘点日": "周二"}),
    )
    drive(state, root, {"数量": 8, "conditions": {"盘点日": "周一"}})
    drive(state, root, {"数量": 16, "conditions": {"盘点日": "周二"}})
    drive(state, root, {"action": "partial"}, epoch=2)
    partial = request(state.user, "tasks/" + root)
    assert (
        partial["state"] == "partial" and partial["partial"] and not partial["failed"]
    )
    assert len(partial["sources"]) == 2 and partial["unmet_requirements"]
    return view, partial


def verify(page, url, view):
    root = view["root_id"]
    page.goto(url + "/?task=" + root + "&view=task")
    card = page.get_by_test_id("delivery")
    expect(card).to_have_attribute("data-root", root)
    expect(page.get_by_test_id("stats")).to_have_count(0)
    expect(page.get_by_test_id("answer")).to_have_count(0)
    expect(button(page, "安全重试")).to_have_count(0)
    for gap in view["unmet_requirements"]:
        expect(card).to_contain_text(gap["reason"])
        expect(card).to_contain_text(gap["next_step"])
    if view["failed"]:
        expect(card).to_contain_text("没有可用成果")
        expect(page.locator(".result-open")).to_have_count(0)
    else:
        expect(card).to_contain_text("部分完成")
        expect(card).to_contain_text("不一致")
        expect(card).to_contain_text("周一")
        expect(card).to_contain_text("周二")
        expect(card.locator(".result-open")).to_have_count(2)
    card.screenshot(path=OUT / ("failed.png" if view["failed"] else "conditions.png"))
    emit(
        "delivery",
        state=view["state"],
        gaps=len(view["unmet_requirements"]),
        sources=len(view["sources"]),
        retry=False,
    )


def time_open(page, link, source):
    page.evaluate("""() => {
        window.elapsed = null
        document.addEventListener('click', () => {
            const started=performance.now()
            const monitor=new MutationObserver(() => {
                if (document.querySelector('dialog.result-panel[open] .result-title')) {
                    window.elapsed=performance.now()-started
                    monitor.disconnect()
                }
            })
            monitor.observe(document.body,{subtree:true,childList:true})
        }, {capture:true,once:true})
    }""")
    link.click()
    dialog = page.get_by_role("dialog", name="成果与来源")
    expect(dialog).to_contain_text("事件 #" + source["ref"])
    expect(dialog).to_contain_text("第 " + str(source["version"]) + " 版")
    elapsed = page.evaluate("window.elapsed")
    button(dialog, "关闭成果").click()
    expect(dialog).to_have_count(0)
    assert elapsed > 0
    return round(elapsed, 2)


def compare(browser, url, state, empty, partial):
    samples = {"base": [], "candidate": []}
    source = max(partial["sources"], key=lambda item: int(item["ref"]))
    pages = {}
    for label, path in (
        ("base", ROOT / ".runtime/P3-10/base/web/dist"),
        ("candidate", ROOT / "web/dist"),
    ):
        ctx = browser.new_context()
        address = url + "/?task=" + partial["root_id"] + "&view=task"
        for uri in (url + "/", address):
            ctx.route(
                uri,
                lambda route, request, path=path: route.fulfill(
                    path=path / "index.html"
                ),
            )
        for file in (path / "assets").iterdir():
            ctx.route(
                url + "/assets/" + file.name,
                lambda route, request, file=file: route.fulfill(path=file),
            )
        page = sign_in(ctx, url, state.accounts["member"])
        if label == "candidate":
            verify(page, url, empty)
            verify(page, url, partial)
            link = page.locator('[data-ref="' + source["ref"] + '"] .result-open')
        else:
            page.goto(address)
            link = button(page, "成果与来源")
        expect(link).to_be_visible()
        pages[label] = page, link
    for i in range(6):
        for label in pages if i % 2 else reversed(pages):
            elapsed = time_open(*pages[label], source)
            if i:
                samples[label].append(elapsed)
    for label, values in samples.items():
        emit(
            "result_open",
            build=label,
            browser=browser.version,
            ms=values,
            p50=median(values),
        )


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    with members() as state:
        empty, partial = cases(state)
        with (
            api() as (url, _),
            sync_playwright() as pw,
            pw.chromium.launch() as browser,
        ):
            compare(browser, url, state, empty, partial)
    emit("summary", status="PASS")
