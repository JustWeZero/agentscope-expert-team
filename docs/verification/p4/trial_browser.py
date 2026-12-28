"""Review real-write authorization before the peer sees anything, then verify the original number."""
from concurrent.futures import ThreadPoolExecutor

from query_ui import (OUT, business, click, emit, execute, expect, lab, members,
                     publish, release, session, sync_playwright, targets, warehouse)


def check(state, page, peer):
    click(page, "智能体中心")
    panel = page.locator("dialog.agent-center[open]").first
    panel.locator("li button").filter(has_text="调拨试跑").filter(has_text="草稿").click()
    click(panel, "试跑")
    trial = page.get_by_role("dialog", name="草稿试跑")
    click(trial, "真实试跑")
    trial.get_by_label("试跑输入").fill('{"quantity": 9}')
    click(trial, "核对本次权限")
    preview = trial.locator(".plan")
    for text in ("operation_id", "quantity", "warehouse-b", "可按原操作号查询", "允许执行 transfer"):
        expect(preview).to_contain_text(text)
    assert not business(peer)
    preview.screenshot(path=OUT / "trial-approval.png")
    with page.expect_response(lambda response: response.url.endswith("/trials") and response.request.method=="POST") as receipt:
        click(preview, "开始真实试跑")
    with ThreadPoolExecutor(1) as pool:
        pool.submit(execute, state, receipt.value.json()).result()
    click(trial, "核实详情")
    detail = page.get_by_role("dialog", name="写入核实详情")
    expect(detail).to_contain_text("warehouse-b")
    expect(detail).to_contain_text("quantity")
    expect(detail.get_by_role("button", name="刷新核实进度")).to_be_enabled()
    detail.screenshot(path=OUT / "trial-receipt.png")
    assert [e["tool"] for e in business(peer)] == ["transfer", "status"]
    assert not trial.get_by_role("button", name="继续试跑").count()
    emit("X40-trial-ui", calls=business(peer), continuation=False)


if __name__ == "__main__":
    with members() as state, warehouse("jobs") as peer, targets(peer), sync_playwright() as pw:
        lab.dual.slot(state.admin)
        release(state.user, publish(state.user, peer, mode="jobs"), "调拨试跑")
        with pw.chromium.launch() as browser:
            check(state, session(state, browser, state.user), peer)
