"""Exercise the personal package-to-expert binding in Chromium without any prebuilt expert."""
import json
import sys
from concurrent.futures import ThreadPoolExecutor

from query_ui import (OUT, ROOT, business, click, emit, execute, expect, lab, members,
                      session, sync_playwright, targets, warehouse)
from entries import request

sys.path.insert(0, str(ROOT / "tests/P4-07"))
from personal import install_package


def review(state, page, peer, source):
    click(page, "智能体中心")
    panel = page.locator("dialog.agent-center[open]").first
    click(panel, "新建智能体")
    click(panel, "外部专家")
    panel.get_by_label("名称", exact=True).fill("库存单项")
    click(panel, "资源与限制")
    pick = panel.get_by_label("外部连接", exact=True)
    pick.select_option(json.dumps([source["origin"], source["id"], source["version"]], separators=(",", ":")))
    with page.expect_response("**/mcp-tools/map") as result:
        click(panel, "检测并绑定单项工具")
    assert result.value.status == 200, result.value.status
    ref = result.value.json()["ref"]
    assert ref["origin"] == "package" and ref["tool"] == "stock_agent"
    expect(panel).to_contain_text("固定工具 stock_agent")
    panel.screenshot(path=OUT / "mapped.png")
    click(panel, "保存草稿")
    expect(panel.get_by_text("已保存草稿", exact=True)).to_be_visible()
    click(panel, "版本")
    click(panel, "无工具预览")
    expect(panel.get_by_label("本次外发范围")).to_contain_text("warehouse-b")
    assert not business(peer)
    panel.get_by_label("版本名称").fill("单项一版")
    click(panel, "发布版本")
    expect(panel.get_by_text("已发布版本", exact=True)).to_be_visible()
    assert not business(peer)
    click(panel, "试跑")
    trial = page.get_by_role("dialog", name="草稿试跑")
    click(trial, "真实试跑")
    trial.get_by_label("试跑输入").fill('{"date":"2026-12-01"}')
    click(trial, "核对本次权限")
    expect(trial.locator(".plan")).to_contain_text("stock_agent")
    assert not business(peer)
    with page.expect_response(lambda r: r.url.endswith("/trials") and r.request.method == "POST") as receipt:
        click(trial, "开始真实试跑")
    with ThreadPoolExecutor(1) as pool:
        pool.submit(execute, state, receipt.value.json()).result()
    expect(trial).to_contain_text("stock-B-2026-12-01")
    data = request(state.user, "trials/" + receipt.value.json()["id"])["snapshot"]
    assert json.loads(data["answer"]) == {"quantity": 12, "ref": "stock-B-2026-12-01"}
    assert len(business(peer)) == 1 and not state.model.book
    assert not trial.get_by_role("button", name="继续试跑").count()
    trial.screenshot(path=OUT / "mapped-query.png")
    emit("G03-ui", mapped=ref, result=data["answer"], events=business(peer), model_posts=0)


if __name__ == "__main__":
    with members() as state, warehouse() as peer, targets(peer):
        lab.dual.slot(state.admin)
        source = install_package(state.user, peer)
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            review(state, session(state, browser, state.user), peer, source)
