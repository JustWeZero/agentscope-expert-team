"""Install SKILL.md, then check visibility as a new member and in a personal space."""

import sys
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-18")]
from cross_revocation import check, credentials, environment, lab, record

OUT = Path(__file__).resolve().parent / ".runtime"
BASE = "settings/capabilities"


def archive(*names):
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as package:
        for name in names:
            body = f"---\nname: {name}\ndescription: 整理每周进展与待办事项。\n---\nList verified changes."
            package.writestr(f"skills/{name}/SKILL.md", body)
    return {"name": "skills.zip", "mimeType": "application/zip", "buffer": buffer.getvalue()}


def button(container, name):
    return container.get_by_role("button", name=name, exact=True)


def login(browser, url, account):
    page = browser.new_page(viewport={"width": 1360, "height": 980})
    page.set_default_timeout(18000)
    page.goto(url)
    page.get_by_test_id("email").fill(account["email"])
    page.get_by_test_id("password").fill(account["password"])
    page.get_by_test_id("submit").click()
    button(page, "个人能力包").click()
    return page, page.get_by_role("dialog", name="个人能力包")


def install(page, dialog, name):
    with page.expect_response("**/settings/capabilities/skills/install") as saved:
        button(dialog, "安装 Skill").click()
    assert saved.value.status == 201, saved.value.text()
    item = saved.value.json()
    assert item["name"] == name and item["active_version"] == 1
    assert "List verified changes" not in saved.value.text()
    expect(dialog.get_by_role("listitem").filter(has_text=name)).to_be_visible()
    return item


def run(online):
    OUT.mkdir(exist_ok=True)
    with environment() as (url, _, key), lab.client(url) as api, lab.client(url) as peer, sync_playwright() as p:
        account = credentials("publisher")
        check(api.post("auth/setup", json=account | {"setup_key": key}), 201)
        browser = p.chromium.launch()
        page, dialog = login(browser, url, account)
        button(dialog, "从 ZIP 安装").click()
        dialog.get_by_label("Skill ZIP 文件").set_input_files(archive("notes", "weekly-report"))
        button(dialog, "预览 Skill").click()
        dialog.get_by_role("radio", name="weekly-report").check()
        dialog.get_by_label("加载方式").select_option("preload")
        expect(dialog).to_contain_text("所有成员")
        page.screenshot(path=OUT / "skill-zip.png")
        item = install(page, dialog, "weekly-report")
        assert item["skill_source"] == "zip"
        assert item["skills"][0]["load"] == "preload"
        if online:
            button(dialog, "仓库").click()
            dialog.get_by_label("GitHub 仓库").fill("anthropics/skills")
            with page.expect_response("**/skills/repository") as tree:
                button(dialog, "浏览仓库").click()
            assert tree.value.ok, tree.value.text()
            dialog.get_by_label("搜索路径").fill("algorithmic-art")
            button(dialog, "skills/algorithmic-art/SKILL.md").click()
            button(dialog, "安装 Skill").wait_for()
            page.mouse.move(0, 0)
            page.screenshot(path=OUT / "skill-repo.png")
            imported = install(page, dialog, "algorithmic-art")
            assert imported["skill_source"]["commit"] == tree.value.json()["commit"]
            record("repository", repository="anthropics/skills", commit=tree.value.json()["commit"])
        member = credentials("reader")
        check(peer.post("auth/register", json=member), 201)
        other, shared = login(browser, url, member)
        row = shared.get_by_role("listitem").filter(has_text="weekly-report")
        expect(row).to_contain_text("空间共享")
        expect(row).to_contain_text("Skill ZIP")
        if online:
            expect(shared.get_by_role("listitem").filter(has_text="algorithmic-art")).to_contain_text("anthropics/skills")
        expect(row.get_by_role("button")).to_have_count(0)
        other.screenshot(path=OUT / "skill-installed.png")
        other.set_viewport_size({"width": 375, "height": 780})
        expect(row).to_be_visible()
        assert shared.evaluate("el => el.scrollWidth <= el.clientWidth")
        shared.get_by_label("搜索能力包").fill("每周")
        expect(shared.get_by_role("listitem")).to_have_count(1)
        other.screenshot(path=OUT / "skill-mobile.png")
        button(dialog, "关闭能力包").click()
        with page.expect_response("**/auth/workspace") as switched:
            page.get_by_test_id("space-personal").click()
        assert switched.value.ok
        button(page, "个人能力包").click()
        button(dialog, "从 ZIP 安装").click()
        dialog.get_by_label("Skill ZIP 文件").set_input_files(archive("personal-only"))
        button(dialog, "预览 Skill").click()
        expect(dialog).to_contain_text("仅自己")
        private = install(page, dialog, "personal-only")
        expect(dialog.get_by_role("listitem")).to_have_count(1)
        for client in [api, peer]:
            listing = check(client.get(BASE), 200).json()["packages"]
            assert all(entry["package_id"] != private["package_id"] for entry in listing)
            assert all(entry["name"] != "personal-only" for entry in listing)
        check(api.patch(BASE + "/" + item["package_id"], json={"revision": item["revision"], "enabled": False}), 200)
        assert "weekly-report" not in check(peer.get(BASE), 200).text
        browser.close()
        record("PASS", zip=True, late_member=True, private=True, revoked=True, online=online)


if __name__ == "__main__":
    run("--online" in sys.argv)
