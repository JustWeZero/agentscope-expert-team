"""Install SKILL.md, then check visibility as a new member and in a personal space."""

import base64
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
            package.writestr(f"skills/{name}/scripts/report.py", "raise RuntimeError('never execute')")
            package.writestr(f"skills/{name}/assets/template.bin", b"\0\xff")
    return {"name": "skills.zip", "mimeType": "application/zip", "buffer": buffer.getvalue()}


def collection():
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as package:
        package.writestr("writing/notes.zip", archive("notes")["buffer"])
        package.writestr("reports/team/weekly.zip", archive("weekly-report")["buffer"])
        package.writestr("extra/summary/SKILL.md", "---\nname: summary\ndescription: 提取摘要。\n---\nSummarize.")
    return {"name": "team-skills.zip", "mimeType": "application/zip", "buffer": buffer.getvalue()}


def button(container, name):
    return container.get_by_role("button", name=name, exact=True)


def login(browser, url, account):
    page = browser.new_page(viewport={"width": 1360, "height": 980})
    page.set_default_timeout(18000)
    page.goto(url)
    page.get_by_test_id("email").fill(account["email"])
    page.get_by_test_id("password").fill(account["password"])
    page.get_by_test_id("submit").click()
    group = page.locator("aside summary", has_text="个人偏好")
    if not group.evaluate("el => el.parentElement.open"):
        group.click()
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
        for method, suffix in [("POST", "/preview/bundle"), ("POST", "/bundle"), ("PUT", "/1/bundle")]:
            response = api.request(method, BASE + suffix, json={})
            assert response.status_code in (404, 405), response.status_code
        browser = p.chromium.launch()
        page, dialog = login(browser, url, account)
        button(dialog, "从 ZIP 安装").click()
        dialog.get_by_label("Skill ZIP 文件").set_input_files(collection())
        button(dialog, "预览 Skill").click()
        expect(dialog.get_by_role("checkbox")).to_have_count(3)
        button(dialog, "取消全选").click()
        button(dialog, "全选").click()
        dialog.get_by_role("checkbox", name="summary").uncheck()
        dialog.locator("article").filter(has_text="weekly-report").locator("summary").click()
        expect(dialog.get_by_text("scripts/report.py").first).to_be_visible()
        dialog.get_by_label("加载方式").select_option("preload")
        expect(dialog).to_contain_text("所有成员")
        page.screenshot(path=OUT / "skill-zip.png")
        page.set_viewport_size({"width": 375, "height": 780})
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
        page.screenshot(path=OUT / "skill-zip-mobile.png")
        page.set_viewport_size({"width": 1360, "height": 980})
        with page.expect_response("**/skills/install") as saved:
            button(dialog, "安装并发布 2 个 Skill").click()
        assert saved.value.status == 201, saved.value.text()
        items = saved.value.json()["packages"]
        assert [p["name"] for p in items] == ["notes", "weekly-report"]
        expect(dialog.get_by_role("listitem")).to_have_count(2)
        expect(button(dialog, "从 ZIP 安装")).to_be_enabled()
        item = items[1]
        assert item["skill_source"] == "zip"
        assert item["skills"][0]["load"] == "preload"
        batch = {"content": base64.b64encode(archive("aaa", "notes")["buffer"]).decode()}
        candidates = check(api.post(BASE + "/skills/preview", json=batch), 200).json()["skills"]
        batch["selections"] = [{"path": s["path"], "fingerprint": s["fingerprint"]} for s in candidates]
        check(api.post(BASE + "/skills/install", json=batch), 409)
        assert [s["name"] for s in check(api.get(BASE), 200).json()["packages"]] == ["notes", "weekly-report"]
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
        expect(row.get_by_role("button")).to_have_count(1)
        with other.expect_download() as downloaded:
            button(row, "下载 Skill ZIP").click()
        with ZipFile(downloaded.value.path()) as package:
            assert package.read("assets/template.bin") == b"\0\xff"
            assert package.read("scripts/report.py") == b"raise RuntimeError('never execute')"
            assert "weekly-report" in package.read("SKILL.md").decode()
        endpoint = BASE + "/skills/" + item["package_id"] + "/archive?digest=" + item["skills"][0]["archive"]["digest"]
        check(peer.get(endpoint), 200)
        other.screenshot(path=OUT / "skill-installed.png")
        other.set_viewport_size({"width": 375, "height": 780})
        expect(row).to_be_visible()
        assert shared.evaluate("el => el.scrollWidth <= el.clientWidth")
        shared.get_by_label("搜索能力包").fill("weekly-report")
        expect(shared.get_by_role("listitem")).to_have_count(1)
        other.screenshot(path=OUT / "skill-mobile.png")
        button(dialog, "关闭能力包").click()
        with page.expect_response("**/auth/workspace") as switched:
            page.get_by_role("button", name="切换工作空间", exact=True).click()
            page.get_by_test_id("space-personal").click()
        assert switched.value.ok
        group = page.locator("aside summary", has_text="个人偏好")
        if not group.evaluate("el => el.parentElement.open"):
            group.click()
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
            private_url = BASE + "/skills/" + private["package_id"] + "/archive?digest=" + private["skills"][0]["archive"]["digest"]
            check(client.get(private_url), 404)
        check(api.patch(BASE + "/" + item["package_id"], json={"revision": item["revision"], "enabled": False}), 200)
        check(peer.get(endpoint), 404)
        assert "weekly-report" not in check(peer.get(BASE), 200).text
        browser.close()
        record("PASS", nested_zip=True, rollback=True, legacy_endpoints=False, late_member=True, private=True, revoked=True, online=online)


if __name__ == "__main__":
    run("--online" in sys.argv)
