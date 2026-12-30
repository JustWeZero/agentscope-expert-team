"""Inspect the production UI with two independent Chromium sessions."""

import sys

from playwright.sync_api import expect, sync_playwright

from support import HERE, environment
from auth import credentials
from onsite import button, fill, screenshot


def submit(page, endpoint, account, key=None):
    if key:
        page.get_by_test_id("setup_key").fill(key)
    elif endpoint == "register":
        button(page, "注册新账号").click()
    fill(page, account)
    with page.expect_response("**/api/v1/auth/" + endpoint) as result:
        page.get_by_test_id("submit").click()
    assert result.value.status == (200 if endpoint == "login" else 201)
    expect(page.get_by_test_id("logout")).to_be_enabled()
    return result.value.json()


def open_panel(page):
    with page.expect_response("**/members") as result:
        group = page.locator("aside summary", has_text="空间管理")
        if not group.evaluate("el => el.parentElement.open"):
            group.click()
        button(page, "空间与成员").click()
    assert result.value.status == 200
    expect(button(page, "生成头像")).to_be_enabled()
    return result.value


def create(page, name):
    open_panel(page)
    button(page, "空间管理").click()
    page.get_by_label("创建共享空间").fill(name)
    with page.expect_response("**/api/v1/spaces") as result:
        button(page, "创建并进入").click()
    assert result.value.status == 201
    expect(page.get_by_test_id("current-space")).to_have_text(name)
    return result.value.json()["workspace_id"]


def check(name):
    output = HERE / ".runtime" / name
    output.mkdir(parents=True)
    with environment(name) as (url, db, key, emit), sync_playwright() as pw:
        browser = pw.chromium.launch()
        emit("browser", chromium=browser.version, contexts=2)
        owner, member = browser.new_page(), browser.new_page()
        for page in [owner, member]:
            page.set_default_timeout(15000)
        owner.goto(url)
        root = submit(owner, "setup", credentials("owner"), key)
        member.goto(url)
        account = credentials("member")
        user = submit(member, "register", account)
        personal = user["workspaces"][1]["workspace_id"]
        public = user["workspace_id"]
        assert public == root["workspace_id"]
        dialog = member.get_by_role("dialog")
        result = open_panel(member)
        assert root["email"] not in result.text()
        assert root["email"] not in dialog.inner_text()
        expect(button(dialog, "邀请")).to_have_count(0)
        expect(button(dialog, "空间管理")).to_have_count(0)
        button(dialog, "生成头像").click()
        expect(dialog.get_by_role("status")).to_contain_text("头像已更新")
        picture = dialog.locator("li img")
        original = picture.get_attribute("src")
        assert picture.evaluate("img => img.naturalWidth === 96")
        sample = dialog.locator("li .portrait").screenshot()
        with member.expect_response("**/auth/avatar") as uploaded:
            dialog.locator("input[type=file]").set_input_files({
                "name": "portrait.png", "mimeType": "image/png", "buffer": sample,
            })
        assert uploaded.value.status == 204
        expect(picture).not_to_have_attribute("src", original)
        expect(dialog.get_by_role("status")).to_contain_text("头像已更新")
        screenshot(member, output, "member")
        member.reload()
        open_panel(member)
        assert picture.evaluate("img => img.naturalWidth === 96")
        button(dialog, "关闭窗口").click()
        member.get_by_role("button", name="切换工作空间", exact=True).click()
        member.get_by_test_id("space-personal").click()
        expect(member.get_by_test_id("current-space")).to_have_text("个人空间")
        member.get_by_test_id("logout").click()
        expect(member.get_by_test_id("login")).to_be_visible()
        emit("avatar", other_email_absent=True, generated=True, uploaded=True, persisted=True)

        shared = create(owner, "研发协作")
        open_panel(owner)
        button(owner, "邀请").click()
        expect(owner.get_by_role("dialog")).to_contain_text(user["email"])
        button(owner, "邀请加入").click()
        expect(button(owner, "撤回邀请")).to_be_enabled()
        screenshot(owner, output, "invited")
        member.goto(url + "/?workspace=" + public)
        joined = submit(member, "login", account)
        assert joined["workspace_id"] == shared
        expect(member.get_by_test_id("current-space")).to_have_text("研发协作")
        assert member.url == url + "/"
        member.goto(url + "/?workspace=" + personal)
        expect(member.get_by_test_id("current-space")).to_have_text("个人空间")
        member.get_by_test_id("logout").click()
        expect(member.get_by_test_id("login")).to_be_visible()
        member.goto(url + "/?workspace=" + shared)
        assert submit(member, "login", account)["workspace_id"] == shared
        expect(member.get_by_test_id("current-space")).to_have_text("研发协作")
        emit("linked", active_link=personal, login_link=shared, invite_beats_link=joined["workspace_id"])

        button(owner, "成员").click()
        button(owner, "设为管理员").click()
        expect(button(owner, "设为成员")).to_be_enabled()
        member.reload()
        open_panel(member)
        button(member, "邀请").click()
        expect(dialog).to_contain_text("暂无可邀请的用户")
        button(dialog, "关闭窗口").click()
        button(owner, "设为成员").click()
        expect(button(owner, "设为管理员")).to_be_enabled()
        screenshot(owner, output, "owner")
        owner.on("dialog", lambda modal: modal.accept())
        button(owner, "移除").click()
        expect(owner.get_by_role("dialog")).to_contain_text("已移除该成员")
        member.goto(url + "/?workspace=" + shared)
        expect(member.get_by_test_id("current-space")).to_have_text("公共空间")
        expect(member.get_by_test_id("space-shared")).to_have_count(0)
        emit("revocation", old_link=shared, fallback=public)
        button(owner, "空间管理").click()
        button(owner, "归档当前空间").click()
        expect(owner.get_by_test_id("current-space")).to_have_text("公共空间")
        owner.goto(url + "/?workspace=" + shared)
        expect(owner.get_by_test_id("space-shared")).to_have_count(0)
        open_panel(owner)
        button(owner, "空间管理").click()
        expect(button(owner, "归档当前空间")).to_be_disabled()
        button(owner, "关闭窗口").click()
        new_public = create(owner, "分析小组")
        owner.get_by_role("button", name="切换工作空间", exact=True).click()
        owner.get_by_test_id("space-public").click()
        expect(owner.get_by_test_id("current-space")).to_have_text("公共空间")
        open_panel(owner)
        button(owner, "空间管理").click()
        owner.get_by_label("替代公共空间").select_option(new_public)
        expect(button(owner, "归档当前空间")).to_be_enabled()
        screenshot(owner, output, "replacement")
        button(owner, "归档当前空间").click()
        for page in [owner, member]:
            if page == member:
                member.goto(url + "/?workspace=" + public)
            expect(page.get_by_test_id("active-workspace")).to_have_text("公共空间#" + new_public)
        member.set_viewport_size({"width": 390, "height": 470})
        button(member, "打开菜单").click()
        open_panel(member)
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
        button(dialog, "关闭窗口").click()
        member.get_by_test_id("logout").click()
        expect(member.get_by_test_id("login")).to_be_visible()
        assert db.execute("SELECT count(*) FROM workspace WHERE kind='personal'").fetchone() == (2,)
        emit("replacement", old_public=public, retired_shared=shared, new_public=new_public,
             without_replacement_disabled=True, narrow_controls=True, extra_personal=0)
        browser.close()


if __name__ == "__main__":
    check(sys.argv[1])
