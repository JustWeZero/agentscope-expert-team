"""Operate the personal package UI with Chromium and the real loopback MCP."""

import base64
import os
import sys
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-18")]
from cross_revocation import check, credentials, environment, lab, record
from protocol import endpoint
from integration import bundle

OUT = Path(__file__).resolve().parent / ".runtime"


def run():
    assert (ROOT / "web/dist/index.html").is_file(), "build the offline web bundle first"
    OUT.mkdir(exist_ok=True)
    calls = []
    with (
        endpoint(calls) as remote,
        patch.dict(os.environ, AET_MCP_ENDPOINTS=remote),
        environment() as (url, _, setup_key),
        lab.client(url) as api,
        sync_playwright() as play,
    ):
        check(api.post("auth/setup", json=credentials("owner") | {"setup_key": setup_key}), 201)
        member = credentials("member")
        check(api.post("auth/register", json=member), 201)
        browser = play.chromium.launch(args=["--disable-background-networking"])
        page = browser.new_page()
        page.set_default_timeout(15000)
        page.goto(url)
        page.get_by_test_id("email").fill(member["email"])
        page.get_by_test_id("password").fill(member["password"])
        page.get_by_test_id("submit").click()
        page.get_by_role("button", name="个人能力包", exact=True).click()
        dialog = page.get_by_role("dialog", name="个人能力包")
        dialog.get_by_label("ZIP 文件").set_input_files({
            "name": "notes.zip", "mimeType": "application/zip",
            "buffer": base64.b64decode(bundle()["content"]),
        })
        dialog.get_by_role("button", name="预览", exact=True).click()
        expect(dialog.get_by_text("note · Read note", exact=True)).to_be_visible()
        dialog.get_by_role("button", name="安装能力包").click()
        expect(dialog.get_by_role("status")).to_contain_text("已安装能力包")
        notes = dialog.get_by_role("listitem").filter(has_text="notes")
        notes.get_by_role("button", name="发布", exact=True).click()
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
        assert not calls
        page.screenshot(path=str(OUT / "capabilities.png"))
        browser.close()
        record("browser", ordinary_member=True, offline_skill=True, remote_mcp=True, downstream_calls=0)
    record("PASS")


if __name__ == "__main__":
    run()
