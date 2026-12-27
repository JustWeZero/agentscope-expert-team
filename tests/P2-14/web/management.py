"""Publish a workspace expert in Chromium. Use a separate member browser to call it."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
import sys
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "server"))
from scopes import (
    API,
    SKILL,
    SENTINEL,
    chat,
    emit,
    lab,
    members,
    publish,
    queue,
    request,
    write,
)


def click(scope, title):
    scope.get_by_role("button", name=title, exact=True).click()


def session(state, browser, user):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.context.add_cookies(
        [
            dict(name=c.name, value=c.value, url=state.url, httpOnly=True)
            for c in user.cookies.jar
        ]
    )
    page.set_default_timeout(14000)
    page.goto(state.url)
    return page


def author(state, page, out):
    click(page, "智能体中心")
    panel = page.locator("dialog.agent-center[open]").first
    click(panel, "空间管理")
    click(panel, "空间 Skill")
    panel.get_by_label("Skill 名称").fill("proofread")
    panel.get_by_label("用途说明").fill("核对来源")
    panel.get_by_label("加载方式").select_option("preload")
    panel.get_by_label("操作说明").fill(SKILL)
    click(panel, "添加到空间")
    click(panel, "新建空间智能体")
    expect(panel.get_by_role("button", name="外部专家")).to_have_count(0)
    panel.get_by_label("名称", exact=True).fill("文档分析")
    panel.get_by_label("职责", exact=True).fill("按原文列出结论和出处。")
    panel.get_by_label("提示词", exact=True).fill(SENTINEL)
    click(panel, "资源与限制")
    model = panel.get_by_label("模型", exact=True)
    assert model.locator("option").count() == 2
    model.select_option(index=1)
    panel.get_by_label("添加工具", exact=True).select_option("native:remember")
    panel.get_by_label("添加Skill", exact=True).select_option(index=1)
    click(panel, "保存草稿")
    expect(panel.get_by_text("已保存草稿", exact=True)).to_be_visible()
    panel.screenshot(path=out / "editor.png")
    click(panel, "试跑")
    expect(page.get_by_text("空间草稿 · 文档分析 · 修订 1", exact=True)).to_be_visible()
    click(page, "关闭试跑")
    click(panel, "版本")
    click(panel, "无工具预览")
    expect(panel.locator(".preview pre")).to_contain_text(SENTINEL)
    panel.get_by_label("版本名称").fill("原文校对")
    click(panel, "发布版本")
    expect(panel.get_by_text("已发布版本", exact=True)).to_be_visible()
    (agent,) = [it for it in request(state.owner, API)["items"] if it["can_edit"]]
    supervisor = write(
        state.owner,
        API,
        dict(
            kind="supervisor",
            name="报告主管",
            model=state.model_ref,
            is_default=True,
            candidates=[dict(id=agent["id"], origin="shared", version=1)],
        ),
        201,
    )
    publish(state.owner, supervisor["id"], "初版")
    click(panel, "刷新记录")
    expect(panel.get_by_text("报告主管 · 第 1 版")).to_be_visible()
    panel.screenshot(path=out / "impact.png")
    click(panel, "关闭智能体中心")
    emit("editor", origin=agent["origin"], impact=1, shared_only=True)
    return agent["id"]


def member(state, page, aid, out):
    click(page, "智能体中心")
    panel = page.locator("dialog.agent-center[open]").first
    expect(panel.get_by_role("button", name="空间管理")).to_have_count(0)
    panel.get_by_role("button", name="文档分析").click()
    expect(panel.get_by_text("空间共享 · 只读")).to_be_visible()
    assert SENTINEL not in panel.inner_text() and SKILL not in panel.inner_text()
    click(panel, "关闭智能体中心")
    click(page, "直接点名")
    dialog = page.get_by_role("dialog", name="选择对话目标")
    option = dialog.get_by_role("button", name="文档分析")
    option.click()
    expect(option).to_contain_text("空间共享")
    dialog.screenshot(path=out / "mention.png")
    click(dialog, "确定")
    holder = lab.dual.slot(state.admin)
    page.get_by_test_id("message").fill("请核对文档中的结论。")
    with page.expect_response(
        lambda r: r.url.endswith("/tasks") and r.request.method == "POST"
    ) as submit:
        page.get_by_test_id("send").click()
        click(page, "确认发送")
    assert (
        submit.value.status == 200
        and submit.value.request.post_data_json["mode"] == "mention"
    )
    root = submit.value.json()["root_id"]

    def answer(self, generation, _text, _call, stream):
        assert self.authorized()
        lab.original_chat(self, generation, chat.ANSWER, None, stream)

    with patch.object(lab.Handler, "chat", answer):
        offer = queue.scan(state.db, holder)
        assert offer and offer.message.root_id == root
        ticket = queue.claim(state.db, holder, offer, timedelta(seconds=120))
        assert ticket and queue.apply(state.db, holder, ticket, "start")
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(lab.run, state, ticket).result(timeout=120)
    expect(page.get_by_test_id("dialogue")).to_have_attribute(
        "data-state", "done", timeout=20000
    )
    assert len(state.model.book) == 1 and SKILL in str(state.model.book[0]["body"])
    request(state.owner, "tasks/" + root, status=404)
    write(state.owner, f"{API}/{aid}/releases/1/disable", {})
    page.goto(state.url)
    expect(page.get_by_text("默认目标已不可用")).to_be_visible()
    expect(page.get_by_test_id("send")).to_be_disabled()
    emit("member", posts=1, admin_task=404, default_unavailable=True)


def main(tag):
    out = HERE / ".runtime" / tag
    out.mkdir(parents=True, exist_ok=True)
    errors = []
    with members() as state, sync_playwright() as pw, pw.chromium.launch() as browser:
        page = session(state, browser, state.owner)
        page.on("pageerror", lambda e: errors.append(str(e)))
        try:
            aid = author(state, page, out)
            page = session(state, browser, state.user)
            page.on("pageerror", lambda e: errors.append(str(e)))
            member(state, page, aid, out)
            assert not errors, errors
        except Exception:
            page.screenshot(path=out / "failure.png")
            raise
    emit("PASS")


if __name__ == "__main__":
    main(sys.argv[1])
