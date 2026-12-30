"""Operate the personal package UI with Chromium and the real loopback MCP."""

import base64
import json
import os
import secrets
import sys
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-18")]
from cross_revocation import check, credentials, environment, lab, record
from integration import skill_zip
from protocol import endpoint

OUT = Path(__file__).resolve().parent / ".runtime"


def run():
    assert (ROOT / "web/dist/index.html").is_file(), "build the offline web bundle first"
    OUT.mkdir(exist_ok=True)
    calls = []
    with (
        endpoint(calls) as remote,
        patch.dict(os.environ, AET_MCP_ENDPOINTS=remote, AET_MASTER_KEY=secrets.token_hex(32)),
        environment() as (url, _, setup_key),
        lab.client(url) as api,
        sync_playwright() as play,
    ):
        check(api.post("auth/setup", json=credentials("owner") | {"setup_key": setup_key}), 201)
        member = credentials("member")
        workspace = check(api.post("auth/register", json=member), 201).json()["workspace_id"]
        check(api.post("settings/variables", json={
            "scope": "personal", "name": "MCP_TOKEN", "value": secrets.token_hex(20),
            "grants": [{"workspace_id": workspace, "host": "127.0.0.1"}],
        }), 201)
        browser = play.chromium.launch(args=["--disable-background-networking"])
        page = browser.new_page()
        page.set_default_timeout(15000)
        page.goto(url)
        page.get_by_test_id("email").fill(member["email"])
        page.get_by_test_id("password").fill(member["password"])
        page.get_by_test_id("submit").click()
        group = page.locator("aside summary", has_text="个人偏好")
        if not group.evaluate("el => el.parentElement.open"):
            group.click()
        page.get_by_role("button", name="个人能力包", exact=True).click()
        dialog = page.get_by_role("dialog", name="个人能力包")
        expect(dialog.get_by_text("离线包")).to_have_count(0)
        dialog.get_by_role("button", name="从 ZIP 安装").click()
        dialog.get_by_label("ZIP 文件").set_input_files({
            "name": "notes.zip", "mimeType": "application/zip",
            "buffer": base64.b64decode(skill_zip()["content"]),
        })
        dialog.get_by_role("button", name="预览 Skill", exact=True).click()
        expect(dialog.get_by_text("Read note", exact=True)).to_be_visible()
        dialog.get_by_role("button", name="安装 Skill").click()
        expect(dialog.get_by_role("status")).to_contain_text("已安装并发布")
        notes = dialog.get_by_role("listitem").filter(has_text="note")
        expect(notes).to_contain_text("版本 1")

        dialog.get_by_role("button", name="MCP 服务", exact=True).click()
        dialog.get_by_label("已登记的 MCP 地址").fill(remote)
        dialog.get_by_role("button", name="预览", exact=True).click()
        expect(dialog.get_by_label("lookup", exact=True)).to_be_checked()
        dialog.get_by_label("包名称").fill("loopback")
        dialog.get_by_label("加载方式").select_option("preload")
        dialog.get_by_label("允许返回的字段").fill("number")
        dialog.get_by_role("button", name="安装能力包").click()
        package = dialog.get_by_role("listitem").filter(has_text="loopback")
        package.get_by_role("button", name="发布", exact=True).click()
        expect(package).to_contain_text("版本 1")
        package.get_by_role("button", name="停用", exact=True).click()
        expect(package).to_contain_text("已停用")
        page.screenshot(path=str(OUT / "capabilities.png"))
        page.set_viewport_size({"width": 375, "height": 780})
        expect(dialog).to_be_visible()
        dialog.get_by_role("button", name="MCP 服务", exact=True).click()
        dialog.get_by_role("button", name="导入 JSON").click()
        sent = []
        page.on("request", lambda req: sent.append(req.post_data_json)
                if "/settings/capabilities/" in req.url and req.method == "POST" else None)
        config = json.dumps({"mcpServers": {
            "loopback": {"type": "http", "url": remote},
            "private": {"url": remote, "headers": {"Authorization": "fixture-secret"}},
            "reports": {"url": remote},
        }})
        dialog.get_by_label("MCP 配置 JSON").fill(config)
        dialog.get_by_role("button", name="解析配置").click()
        expect(dialog.get_by_text("已有同名能力包", exact=False)).to_be_visible()
        expect(dialog.get_by_role("alert")).to_contain_text("headers")
        expect(dialog.get_by_role("radio", name="reports")).to_be_checked()
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
        dialog.get_by_role("button", name="使用所选服务").click()
        expect(dialog.get_by_label("包名称")).to_have_value("reports")
        expect(dialog.get_by_label("已登记的 MCP 地址")).to_have_value(remote)
        assert not sent
        dialog.get_by_label("鉴权方式").select_option("bearer")
        dialog.get_by_label("凭据来源").select_option("variable")
        variable = dialog.get_by_label("凭据变量名称")
        variable.fill("MCP_TOKEN")
        dialog.get_by_role("button", name="预览", exact=True).click()
        expect(dialog.get_by_label("lookup", exact=True)).to_be_checked()
        assert sent == [{"endpoint": remote, "credential_variable": "MCP_TOKEN"}]
        dialog.get_by_label("包名称").fill("loopback")
        install = dialog.get_by_role("button", name="安装能力包")
        expect(install).to_be_disabled()
        dialog.get_by_label("包名称").fill("reports")
        dialog.get_by_label("lookup", exact=True).uncheck()
        expect(install).to_be_disabled()
        dialog.get_by_label("lookup", exact=True).check()
        dialog.get_by_label("允许返回的字段").fill("status，number")
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
        install.click()
        reports = dialog.get_by_role("listitem").filter(has_text="reports")
        expect(reports).to_contain_text("待发布")
        assert len(sent) == 2 and "fixture-secret" not in json.dumps(sent)
        assert sent[1]["selected"] == [{"name": "lookup", "load": "lazy", "fields": ["status", "number"]}]
        dialog.get_by_label("搜索能力包").fill("reports")
        expect(package).to_have_count(0)
        reports.get_by_role("button", name="刷新").click()
        dialog.get_by_role("button", name="预览", exact=True).click()
        expect(dialog.get_by_label("允许返回的字段")).to_have_value("status, number")
        dialog.get_by_label("凭据来源").select_option("variable")
        address = dialog.get_by_label("已登记的 MCP 地址")
        address.fill(remote + "-changed")
        expect(dialog.get_by_role("button", name="保存刷新")).to_have_count(0)
        assert variable.input_value() == "MCP_TOKEN", "same-origin edit lost the credential variable"
        address.fill("https://other.example.com/mcp")
        expect(variable).to_have_value("")
        address.fill(remote)
        expect(variable).to_have_value("MCP_TOKEN")
        dialog.get_by_role("button", name="预览", exact=True).click()
        with page.expect_response(lambda r: r.request.method == "PUT" and "/remote?" in r.url) as saved:
            dialog.get_by_role("button", name="保存刷新").click()
        assert saved.value.ok and saved.value.json()["credential_variable"] == "MCP_TOKEN"
        assert not calls
        record("json_import", width=375, duplicate_protected=True, downstream_calls=0)
        browser.close()
        record("browser", ordinary_member=True, offline_skill=True, remote_mcp=True, downstream_calls=0)
    record("PASS")


if __name__ == "__main__":
    run()
