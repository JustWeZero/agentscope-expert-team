"""Run against an empty cluster and the built web client."""
import os
import secrets
import sys
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "wire"), str(HERE.parent / "P4-10")]
from a2a_wire_peer import peer
from workspace import button, check, credentials, environment, expect, lab, login, record, sync_playwright


def exercise(page, title, service):
    button(page, title).click()
    panel = page.get_by_role("dialog", name=title)
    def click(label):
        button(panel, label).click()
        expect(button(panel, "关闭" + title)).to_be_enabled()
        if panel.get_by_role("alert").count():
            raise AssertionError(panel.get_by_role("alert").inner_text())

    click("A2A Agent")
    panel.get_by_label("Agent Card 地址").fill(service.card_url)
    click("读取卡片")
    expect(panel).to_contain_text(service.endpoint)
    panel.get_by_label("服务凭据", exact=True).fill(service.token)
    click("保存草稿")
    click("只读检测")
    panel.get_by_label("stock", exact=True).check()
    panel.get_by_label("允许外发的字段").fill("date")
    click("保存能力配置")
    click("只读检测")
    panel.get_by_label("版本名称").fill("乙仓盘点")
    click("发布连接")
    click("影响预览")
    expect(panel).to_contain_text("版本 1 · 乙仓盘点")
    expect(panel.get_by_label("服务凭据", exact=True)).to_have_value("")
    assert service.token not in panel.inner_text()
    assert all(path == "/card" and not auth for _, path, _, auth in service.calls)
    panel.locator(".content").evaluate("el => el.scrollTop = 0")
    page.screenshot(path=HERE / ("space.png" if title == "智能体接入中心" else "personal.png"))
    button(panel, "关闭" + title).click()


def main():
    with (
        peer() as service,
        patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32),
                   AET_MCP_ENDPOINTS=service.card_url + "," + service.endpoint),
        environment() as (url, db, key),
        lab.client(url) as admin, lab.client(url) as member, sync_playwright() as play,
    ):
        owner, person = [credentials(name) for name in ("owner", "member")]
        check(admin.post("auth/setup", json=owner | {"setup_key": key}), 201)
        check(member.post("auth/register", json=person), 201)
        browser = play.chromium.launch()
        page = login(browser, url, owner)
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        exercise(page, "智能体接入中心", service)
        exercise(page, "个人连接", service)
        for client, path, count in [(admin,"agents",2),(admin,"workspace/agent-definitions",1),(member,"agents",1)]:
            options = check(client.get(path), 200).json()["options"]
            workers = [x for x in options["candidates"] if x.get("protocol") == "A2A" and x["ref"]["version"]]
            assert len(workers) == count, workers
            assert all(x["tool_names"] == ["stock"] for x in workers)
        assert not errors
        record("A2A-catalog", chromium=browser.version, postgres=db.info.server_version,
               personal=1, shared=1, member=1, reads=len(service.calls), business=0, page_errors=errors)
        browser.close()


if __name__ == "__main__":
    main()
