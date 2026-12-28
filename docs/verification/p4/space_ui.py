"""Bind both types of definitions to one workspace release in Chromium."""
from concurrent.futures import ThreadPoolExecutor

from query_ui import (OUT, business, click, emit, execute, expect, lab, members,
                      session, sync_playwright, targets, warehouse)
from entries import publish, request


def bind(state, page, peer, shared):
    click(page, "智能体中心")
    panel = page.locator("dialog.agent-center[open]").first
    if shared:
        click(panel, "空间管理")
    click(panel, "新建空间智能体" if shared else "新建智能体")
    click(panel, "外部专家")
    panel.get_by_label("名称", exact=True).fill("空间库存" if shared else "个人库存")
    click(panel, "资源与限制")
    pick = panel.get_by_label("外部连接", exact=True)
    expect(pick.locator("option")).to_have_count(2)
    pick.select_option(index=1)
    expect(panel).to_contain_text("固定工具 stock_agent")
    panel.screenshot(path=OUT / f"shared-{shared}.png")
    click(panel, "保存草稿")
    expect(panel.get_by_text("已保存草稿", exact=True)).to_be_visible()
    click(panel, "版本")
    click(panel, "无工具预览")
    expect(panel.get_by_label("本次外发范围")).to_contain_text("warehouse-b")
    assert len(business(peer)) == (0 if shared else 1)
    panel.get_by_label("版本名称").fill("单项一版")
    click(panel, "发布版本")
    expect(panel.get_by_text("已发布版本", exact=True)).to_be_visible()
    assert len(business(peer)) == (0 if shared else 1)
    if not shared:
        return
    click(panel, "试跑")
    trial = page.get_by_role("dialog", name="草稿试跑")
    click(trial, "真实试跑")
    trial.get_by_label("试跑输入").fill('{"date":"2026-12-01"}')
    click(trial, "核对本次权限")
    expect(trial.locator(".plan")).to_contain_text("stock_agent")
    assert len(business(peer)) == (0 if shared else 1)
    with page.expect_response(lambda r: r.url.endswith("/trials") and r.request.method == "POST") as receipt:
        click(trial, "开始真实试跑")
    with ThreadPoolExecutor(1) as pool:
        pool.submit(execute, state, receipt.value.json()).result()
    expect(trial).to_contain_text("stock-B-2026-12-01")
    request(state.user, "trials/" + receipt.value.json()["id"], status=404)
    assert len(business(peer)) == 1
    emit("G09-workspace-trial", events=business(peer))


def review(state, page, peer, name, count):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    click(page, "直接点名")
    picker = page.get_by_role("dialog", name="选择对话目标")
    picker.locator(".option").filter(has_text=name).click()
    click(picker, "确定")
    page.get_by_label("消息", exact=True).fill('{"date":"2026-12-01"}')
    review = page.get_by_role("dialog", name="确认发送范围")
    click(page, "发送消息")
    expect(review).to_contain_text("stock_agent")
    assert len(business(peer)) == count
    for text in ("不发送文件", "只读", "date", "warehouse-b", "核实"):
        expect(review).to_contain_text(text)
    assert peer.token not in review.inner_text()
    review.screenshot(path=OUT/f"g09-before-{count}.png")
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
    assert len(business(peer)) == count + 1 and not state.model.book
    page.screenshot(path=OUT / f"g09-result-{count}.png")
    emit("G09-review", name=name, root=receipt["root_id"], event=business(peer)[-1])
    return receipt["root_id"]


if __name__ == "__main__":
    with members() as state, warehouse() as peer, targets(peer):
        lab.dual.slot(state.admin)
        request(state.third, "auth/register", state.accounts["third"], 201)
        request(state.third, "auth/workspace", {"workspace_id": state.public})
        ref = publish(state.owner, peer, name="乙仓查询", shared=True)
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            for client, shared in [(state.owner, True), (state.user, False)]:
                page = session(state, browser, client)
                try:
                    bind(state, page, peer, shared)
                except Exception:
                    page.screenshot(path=OUT / "g09-failed.png")
                    raise
                page.close()
            for n, (client, other, name) in enumerate([(state.user, state.third, "个人库存"),
                                                       (state.third, state.user, "空间库存")], 1):
                root = review(state, session(state, browser, client), peer, name, n)
                for link in ("tasks/" + root, "files?root_id=" + root):
                    request(other, link, status=404)
            assert all(e["arguments"] == {"date":"2026-12-01"} for e in business(peer))
            emit("G09-results", allowed=3, cross_member=404, secret_disclosed=False)
