"""Use the current instance for history and a pinned event for conversion."""

from pathlib import Path
from playwright.sync_api import expect, sync_playwright

from scopes import emit


def click(scope, label):
    scope.get_by_role("button", name=label, exact=True).click()


def verify(state, receipt, tag):
    out = Path(__file__).parent / ".runtime" / tag
    out.mkdir(parents=True, exist_ok=True)
    calls = len(state.model.book)
    errors = []
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1110, "height": 780})
        page.set_default_timeout(11000)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.context.add_cookies(
            [
                dict(name=c.name, value=c.value, url=state.url, httpOnly=True)
                for c in state.user.cookies.jar
            ]
        )
        page.goto(state.url + "/?task=" + receipt["root_id"])
        try:
            page.get_by_role("button", name="成果与来源", exact=True).last.click()
            click(page, "转为个人记忆")
            panel = page.get_by_role("dialog", name="从成果保存个人记忆")
            panel.get_by_label("记忆名称").fill("second")
            click(panel, "保存记忆")
            expect(panel.get_by_text("已保存个人记忆 · 第 1 版")).to_be_visible()
            click(panel, "关闭记忆")
            click(page, "关闭成果")
            click(page, "个人记忆与实例历史")
            panel = page.get_by_role("dialog", name="个人记忆与实例历史")
            expect(panel.get_by_text("乙第二行")).to_be_visible()
            click(panel, "编辑记忆 second")
            panel.get_by_label("记忆内容").fill("乙第二行已复核")
            click(panel, "保存记忆")
            expect(panel.get_by_text("乙第二行已复核")).to_be_visible()
            panel.screenshot(path=out / "memory.png")
            panel.get_by_label("搜索记忆").fill("复核")
            click(panel, "搜索")
            expect(panel.get_by_role("article")).to_have_count(1)
            click(panel, "实例历史")
            expect(panel.get_by_role("article")).to_have_count(2)
            assert "甲实例" not in panel.inner_text()
            page.set_viewport_size({"width": 390, "height": 790})
            expect(panel.get_by_text("乙第一行")).to_be_visible()
            assert panel.evaluate("(d) => d.scrollWidth <= d.clientWidth")
            panel.screenshot(path=out / "history.png")
            click(panel, "关闭记忆")
            assert len(state.model.book) == calls and not errors, errors
            emit(
                "browser",
                source="second",
                revision=2,
                history=2,
                additional_inference=0,
            )
        except Exception:
            page.screenshot(path=out / "failure.png")
            raise
