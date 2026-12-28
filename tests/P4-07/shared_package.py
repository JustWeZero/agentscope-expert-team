"""Public package mapping shown in Chromium against an independent MCP service."""

import logging
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / name) for name in ("docs/verification/p4", "tests/P2-14/web")]
from entries import business, emit, lab, members, request, targets, warehouse
from management import click, session
from personal import install_package

OUT = ROOT / ".runtime/shared-package"
NAME = "个人乙仓"
EXPERT = "库存核对"
TOOL = "stock_agent"


def mapping(state, page, peer):
    click(page, "智能体中心")
    editor = page.locator("dialog.agent-center[open]")
    click(editor, "新建智能体")
    click(editor, "外部专家")
    editor.get_by_label("名称", exact=True).fill(EXPERT)
    click(editor, "资源与限制")
    selector = editor.get_by_label("外部连接", exact=True)
    package = next(p for p in request(state.owner, "settings/capabilities")["packages"]
                   if p["can_manage"] and p["name"] == NAME)
    label = f"空间共享 · {NAME} #{package['package_id']} · {TOOL}"
    choice = selector.locator("option").filter(has_text=label)
    selector.select_option(choice.get_attribute("value"))
    selected = selector.locator("option:checked")
    before = selected.inner_text()
    editor.screenshot(path=OUT/"before.png")
    with page.expect_response("**/mcp-tools/map") as response:
        click(editor, "检测并绑定单项工具")
    assert response.value.status == 200
    expect(selected).to_contain_text("单项专家")
    after = selected.inner_text()
    editor.screenshot(path=OUT/"after.png")
    assert not business(peer)
    emit("map", before=before, after=after, calls=0)
    assert label + " · 单项专家" in after


if __name__ == "__main__":
    logging.disable(logging.INFO)
    OUT.mkdir(parents=True, exist_ok=True)
    with members() as state, warehouse() as peer, targets(peer):
        lab.dual.slot(state.admin)
        install_package(state.owner, peer)
        install_package(state.user, peer)
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            mapping(state, session(state, browser, state.user), peer)
