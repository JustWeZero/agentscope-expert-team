"""Use the production Web bundle and verify the copied key against the API."""

import sys
from datetime import datetime, timedelta, timezone

from playwright.sync_api import expect, sync_playwright

from workload import KEYS, ME, OUT, credentials, environment, lab


def run(name):
    images = OUT / name
    images.mkdir(parents=True)
    with (
        environment(name) as (url, db, owner, _, emit),
        lab.client(url) as member,
        lab.client(url) as client,
        sync_playwright() as pw,
    ):
        user = credentials("member")
        assert member.post("auth/register", json=user).status_code == 201
        browser = pw.chromium.launch()
        page = browser.new_page(
            viewport={"width": 1280, "height": 800}, locale="zh-CN", timezone_id="Asia/Kathmandu",
        )
        page.add_init_script("""
            Object.defineProperty(navigator, 'clipboard', {value: {
                writeText: async value => { window.testCopy = value }
            }})
        """)
        page.set_default_timeout(10000)
        emit("browser", chromium=browser.version, role="member", zone="Asia/Kathmandu")

        def click(label):
            page.get_by_role("button", name=label, exact=True).click()

        def capture(label, mask=None):
            dialog = page.get_by_role("dialog")
            expect(dialog).to_be_visible()
            assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
            page.screenshot(path=images / (label + ".png"), mask=[mask] if mask else [], mask_color="#cddad7")
            emit("screenshot", image=label, masked=bool(mask), viewport=page.viewport_size)

        page.goto(url)
        for field, value in user.items():
            page.get_by_test_id(field).fill(value)
        page.get_by_test_id("submit").click()
        expect(page.get_by_test_id("home")).to_be_visible()
        group = page.locator("aside summary", has_text="个人偏好")
        if not group.evaluate("el => el.parentElement.open"):
            group.click()
        click("个人 API 密钥")
        expect(page.get_by_text("还没有个人 API 密钥")).to_be_visible()
        click("新建密钥")
        page.get_by_label("密钥名称").fill("每日简报")
        field = page.locator("#key-expiry")
        field.fill("2020-01-10T12:00")
        click("生成密钥")
        expect(page.get_by_role("alert")).to_contain_text("晚于当前时间")
        assert member.get(KEYS).json()["keys"] == []
        capture("invalid")
        click("取消")
        click("新建密钥")
        page.get_by_label("密钥名称").fill("每日简报")
        zone = timezone(timedelta(hours=5, minutes=45))
        target = (datetime.now(zone) + timedelta(days=7)).replace(second=0, microsecond=0)
        field.fill(target.strftime("%Y-%m-%dT%H:%M"))
        capture("create")
        with page.expect_response(lambda r: r.url.endswith("/" + KEYS) and r.request.method == "POST") as issued:
            click("生成密钥")
        result = issued.value
        assert result.status == 201 and datetime.fromisoformat(result.json()["expires_at"]) == target
        token = page.locator("#issued-key")
        expect(token).to_be_visible()
        click("复制")
        expect(page.get_by_text("已复制", exact=True)).to_be_visible()
        secret = page.evaluate("window.testCopy")
        assert secret == token.input_value() == result.json()["token"]
        assert secret not in page.evaluate("JSON.stringify([localStorage, sessionStorage])")
        client.headers["Authorization"] = "Bearer " + secret
        assert client.get(ME).json()["email"] == user["email"]
        assert client.get("conversations").json()["recent"] == []
        assert owner.get(KEYS).json()["keys"] == []
        emit("copied", request_id=result.headers["x-request-id"], bound="1", expiry=target,
             own_identity=True, other_keys=0, persistent_secret=False)
        capture("issued", token)
        click("完成")
        expect(token).to_have_count(0)
        expect(page.get_by_text("有效", exact=True)).to_be_visible()
        capture("list")
        click("关闭窗口")
        page.reload()
        expect(page.get_by_test_id("home")).to_be_visible()
        page.set_viewport_size({"width": 375, "height": 720})
        click("打开菜单")
        group = page.locator("aside summary", has_text="个人偏好")
        if not group.evaluate("el => el.parentElement.open"):
            group.click()
        click("个人 API 密钥")
        expect(page.get_by_text("有效", exact=True)).to_be_visible()
        expect(token).to_have_count(0)
        assert secret not in page.content()
        capture("narrow")
        click("撤销 每日简报")
        capture("confirm")
        click("取消")
        assert client.get(ME).status_code == 200
        click("撤销 每日简报")
        click("确认撤销")
        expect(page.get_by_text("已撤销", exact=True)).to_be_visible()
        capture("revoked")
        assert client.get(ME).status_code == 401
        assert member.get(KEYS).json()["keys"][0]["status"] == "revoked"
        assert db.execute("SELECT count(*) FROM personal_api_key WHERE revoked_at IS NOT NULL").fetchone() == (1,)
        emit("revoked", persisted=1, bearer_status=401)
        browser.close()


if __name__ == "__main__":
    run(sys.argv[1])
