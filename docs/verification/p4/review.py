"""Review the saved configuration and changed service in a real member browser."""

import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path[:0] = [str(ROOT / "tests" / folder) for folder in ("P2-14/web", "P4-02", "e2e/external")]
from connections import publish, targets
from management import click, emit, members, session
from warehouse import warehouse


def review(page, peer, out):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    click(page, "个人连接")
    panel = page.get_by_role("dialog", name="个人连接")
    expect(panel.get_by_label("连接名称")).to_have_value("乙仓")
    expect(panel.locator("input[type=password]")).to_have_value("")
    assert peer.token not in panel.inner_text()
    peer.drift("output")
    click(panel, "只读检测")
    expect(panel).to_contain_text("结果类型")
    expect(panel).to_contain_text("更新")
    expect(panel.get_by_role("button", name="只读检测")).to_be_enabled()
    assert not any(row["method"] == "tools/call" for row in peer.events())
    for width, height in [(1280, 900), (390, 844)]:
        page.set_viewport_size({"width": width, "height": height})
        panel.screenshot(path=out / f"connections-{width}.png")
        overflow = panel.evaluate("(el) => el.scrollWidth - el.clientWidth")
        emit("review_connection", width=width, overflow=overflow, changed="output", business=0)
        assert overflow <= 1
    assert not errors, errors


if __name__ == "__main__":
    out = ROOT / ".runtime/m4-5bb2047"
    out.mkdir(parents=True, exist_ok=True)
    with members() as state, warehouse() as peer, targets(peer), sync_playwright() as pw:
        publish(state.user, peer)
        with pw.chromium.launch() as browser:
            review(session(state, browser, state.user), peer, out)
