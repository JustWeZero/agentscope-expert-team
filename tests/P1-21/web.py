"""Drive the variable panel in two fresh browser sessions on the loopback API."""

import os
import secrets
import sys
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-18")]
from cross_revocation import check, credentials, environment, lab, record

OUT = Path(__file__).resolve().parent / ".runtime"
ENDPOINT = "**/api/v1/settings/variables"


def login(browser, url, account):
    page = browser.new_page()
    page.set_default_timeout(15000)
    page.goto(url)
    page.get_by_test_id("email").fill(account["email"])
    page.get_by_test_id("password").fill(account["password"])
    with page.expect_response("**/api/v1/auth/login") as login_response:
        page.get_by_test_id("submit").click()
    assert login_response.value.status == 200
    page.locator("aside summary", has_text="空间管理").click()
    with page.expect_response(ENDPOINT) as inventory:
        page.get_by_role("button", name="运行变量", exact=True).click()
    assert inventory.value.status == 200
    return page


def save(page, name, host, value):
    page.get_by_role("button", name="新增变量").click()
    page.get_by_label("变量名称").fill(name)
    page.get_by_label("变量值").fill(value)
    page.get_by_label("主机", exact=True).fill(host)
    with page.expect_response(lambda r: r.url.endswith("/settings/variables") and r.request.method == "POST") as saved:
        page.get_by_role("button", name="保存变量").click()
    assert saved.value.status == 201 and value not in saved.value.text()
    expect(page.get_by_role("status")).to_contain_text("已保存变量")
    return saved.value.json()


def run():
    assert (ROOT / "web/dist/index.html").is_file(), "build the offline web bundle first"
    OUT.mkdir(exist_ok=True)
    with (
        patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32)),
        environment() as (url, _, setup_key),
        lab.client(url) as api,
        sync_playwright() as play,
    ):
        owner, member = credentials("owner"), credentials("member")
        check(api.post("auth/setup", json=owner | {"setup_key": setup_key}), 201)
        check(api.post("auth/register", json=member), 201)
        browser = play.chromium.launch(args=["--disable-background-networking"])
        admin_page = login(browser, url, owner)
        guest_page = login(browser, url, member)
        owner_secret, member_secret = secrets.token_hex(20), secrets.token_hex(20)

        save(admin_page, "OWNER_ONLY", "private.example", owner_secret)
        admin_page.get_by_role("button", name="平台预置").click()
        save(admin_page, "SHARED_TOKEN", "tools.example", secrets.token_hex(20))

        save(guest_page, "MY_TOKEN", "personal.example", member_secret)
        expect(guest_page.get_by_text("OWNER_ONLY", exact=True)).to_have_count(0)
        guest_page.get_by_role("button", name="平台预置").click()
        with guest_page.expect_response(ENDPOINT):
            guest_page.get_by_role("button", name="关闭运行变量").click()
            guest_page.get_by_role("button", name="运行变量", exact=True).click()
        guest_page.get_by_role("button", name="平台预置").click()
        expect(guest_page.get_by_text("SHARED_TOKEN", exact=True)).to_be_visible()
        expect(guest_page.get_by_role("button", name="新增变量")).to_have_count(0)
        expect(guest_page.get_by_role("button", name="轮换 SHARED_TOKEN")).to_have_count(0)

        guest_page.get_by_role("button", name="个人变量").click()
        guest_page.get_by_role("button", name="轮换 MY_TOKEN").click()
        expect(guest_page.get_by_label("新变量值")).to_have_value("")
        rotated = secrets.token_hex(20)
        guest_page.get_by_label("新变量值").fill(rotated)
        with guest_page.expect_response(lambda r: r.request.method == "PATCH" and "/settings/variables/" in r.url) as changed:
            guest_page.get_by_role("button", name="轮换变量", exact=True).click()
        assert changed.value.status == 200 and rotated not in changed.value.text()
        expect(guest_page.get_by_text("版本 2", exact=True)).to_be_visible()
        assert all(value not in guest_page.content() for value in (owner_secret, member_secret, rotated))
        guest_page.screenshot(path=str(OUT / "variables.png"))
        guest_page.once("dialog", lambda confirm: confirm.accept())
        guest_page.get_by_role("button", name="撤销授权").click()
        expect(guest_page.get_by_text("尚无可用主机授权。")).to_be_visible()
        guest_page.once("dialog", lambda confirm: confirm.accept())
        guest_page.get_by_role("button", name="删除 MY_TOKEN").click()
        expect(guest_page.get_by_text("此范围暂无变量。")).to_be_visible()
        record("browser", chromium=browser.version, contexts=2, metadata_only=True)
        browser.close()
    record("PASS")


if __name__ == "__main__":
    run()
