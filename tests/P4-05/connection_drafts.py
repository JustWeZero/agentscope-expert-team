"""Browser regression for a public card followed by a deferred Bearer binding."""
import os
import secrets
import sys
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright


def exercise(page, card_url, token):
    def button(scope, name):
        return scope.get_by_role("button", name=name, exact=True)

    entry = button(page, "个人连接")
    style = """el => {
        const css = getComputedStyle(el)
        return [css.fontSize, css.fontWeight, css.padding, css.gap,
                el.clientHeight, el.querySelector('svg').getBoundingClientRect().width]
    }"""
    assert entry.evaluate(style) == button(page, "个人能力包").evaluate(style)
    entry.click()
    panel = page.get_by_role("dialog", name="个人连接")

    def click(name):
        button(panel, name).click()
        expect(button(panel, "关闭个人连接")).to_be_enabled()
        expect(panel.get_by_role("alert")).to_have_count(0)

    click("新建连接")
    click("A2A Agent")
    panel.get_by_label("Agent Card 地址").fill(card_url)
    control = panel.get_by_label("协议绑定").bounding_box()
    read = button(panel, "读取卡片").bounding_box()
    assert abs(control["y"] - read["y"]) <= 1 and abs(control["height"] - read["height"]) <= 1
    click("读取卡片")
    credential = panel.get_by_label("服务凭据", exact=True)
    assert not credential.evaluate("el => el.required")
    click("保存草稿")
    click("只读检测")
    panel.get_by_label("stock", exact=True).check()
    panel.get_by_label("允许外发的字段").fill("date")
    click("保存能力配置")
    click("只读检测")
    panel.get_by_label("版本名称").fill("公开技能")
    expect(button(panel, "发布连接")).to_be_disabled()
    credential.fill(token)
    click("保存草稿")
    expect(credential).to_have_value("")
    click("只读检测")
    panel.get_by_label("版本名称").fill("乙仓盘点")
    click("发布连接")
    expect(panel).to_contain_text("版本 1 · 乙仓盘点")
    assert token not in panel.inner_text()
    button(panel, "关闭个人连接").click()


def main():
    here = Path(__file__).resolve().parent
    sys.path[:0] = [str(here / "wire"), str(here.parent / "P4-10")]
    from a2a_wire_peer import peer
    from workspace import check, credentials, environment, lab, login

    with (
        peer() as service,
        patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32),
                   AET_MCP_ENDPOINTS=service.card_url + "," + service.endpoint),
        environment() as (url, _, key), lab.client(url) as admin,
        sync_playwright() as play, play.chromium.launch() as browser,
    ):
        owner = credentials("owner")
        check(admin.post("auth/setup", json=owner | {"setup_key": key}), 201)
        exercise(login(browser, url, owner), service.card_url, service.token)
        assert all(path == "/card" and not auth for _, path, _, auth in service.calls)


if __name__ == "__main__":
    main()
