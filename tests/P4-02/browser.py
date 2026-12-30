import os
import secrets
from statistics import median
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from verify import HERE, calls, check, credentials, environment, lab, record, targets, warehouse


def run():
    assert __debug__
    with (
        warehouse() as peer, warehouse("submit") as submit, targets(peer, submit),
        patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32)),
        environment() as (url, db, key), lab.client(url) as api,
        sync_playwright() as play,
    ):
        check(api.post("auth/setup", json=credentials("owner") | {"setup_key": key}), 201)
        member = credentials("member")
        check(api.post("auth/register", json=member), 201)
        browser = play.chromium.launch(args=["--disable-background-networking"])
        page = browser.new_page(viewport={"width": 1360, "height": 940})
        page.set_default_timeout(10000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(url)
        page.get_by_test_id("email").fill(member["email"])
        page.get_by_test_id("password").fill(member["password"])
        page.get_by_test_id("submit").click()
        group = page.locator("aside summary", has_text="个人偏好")
        if not group.evaluate("el => el.parentElement.open"):
            group.click()
        page.get_by_role("button", name="个人连接", exact=True).click()
        panel = page.get_by_role("dialog", name="个人连接")

        def button(name):
            return panel.get_by_role("button", name=name, exact=True)

        def field(name):
            return panel.get_by_label(name, exact=True)

        def click(name):
            button(name).click()
            expect(button("关闭个人连接")).to_be_enabled()

        def capture(name):
            assert peer.token not in panel.inner_text() and submit.token not in panel.inner_text()
            expect(field("服务凭据")).to_have_value("")
            page.screenshot(path=HERE / (name + ".png"))

        def create(service, name):
            field("连接名称").fill(name)
            field("MCP 地址").fill(service.url)
            field("服务凭据").fill(service.token)
            click("保存草稿")
            expect(button("只读检测")).to_be_enabled()

        def measure():
            before = len(peer.events())
            button("只读检测").evaluate("""button => {
              button.addEventListener("click", () => {
                window.elapsed = null
                const start = performance.now()
                const dialog = button.closest("dialog")
                const obs = new MutationObserver(() => {
                  if (!button.matches(':disabled') && dialog.innerText.includes("只读检测完成。")
                      && dialog.innerText.includes("stock_agent")) {
                    window.elapsed = performance.now() - start
                    obs.disconnect()
                  }
                })
                obs.observe(dialog, {subtree:true, attributes:true, childList:true})
              }, {once:true})
            }""")
            with page.expect_response("**/detect") as sent:
                click("只读检测")
            assert sent.value.status == 200
            expect(panel.get_by_role("status")).to_have_text("只读检测完成。")
            elapsed = round(page.evaluate("window.elapsed"), 2)
            methods = [e["method"] for e in peer.events()[before:]]
            assert methods == ["initialize", "notifications/initialized", "tools/list"]
            assert elapsed > 0 and not calls(peer)
            record("X33-detect", ms=elapsed, methods=methods, status=200,
                   request_id=sent.value.headers["x-request-id"], business=len(calls(peer)))
            return elapsed

        try:
            create(peer, "乙仓库存")
            click("只读检测")
            field("stock_agent").check()
            click("保存能力配置")
            first, *warm = [measure() for _ in range(6)]
            record("X33-time", first_ms=first, repeat_median_ms=median(warm),
                   repeat_range_ms=[min(warm), max(warm)], chromium=browser.version)
            expect(panel).to_contain_text("检测通过")
            for width in (390, 1280):
                page.set_viewport_size({"width": width, "height": 850})
                search = field("搜索连接").bounding_box()
                assert search["height"] <= 44
                assert field("MCP 地址").bounding_box()["width"] >= min(width - 65, 660)
                assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
                capture(f"catalog-{width}")
            field("试跑参数").fill('{"date":"2026-12-01"}')
            click("只读试跑")
            expect(panel).to_contain_text("stock-B-2026-12-01")
            assert len(calls(peer)) == 1
            field("版本名称").fill("十二月初版")
            click("发布连接")
            expect(button("版本 1 · 十二月初版")).to_be_visible()
            peer.drift("schema")
            click("只读检测")
            expect(panel).to_contain_text("stock_agent 更新了参数")
            expect(button("发布连接")).to_be_disabled()
            expect(panel).to_contain_text("新增 site")
            panel.get_by_text("参数结构与结果类型").click()
            panel.get_by_text("参数结构与结果类型").evaluate("el => el.scrollIntoView({block:'center'})")
            expect(panel).to_contain_text("site")
            capture("changes")
            peer.drift("none")
            click("恢复为草稿")
            expect(button("发布连接")).to_be_disabled()
            click("只读检测")
            click("复制连接")
            expect(panel).to_contain_text("同一地址已有连接")
            expect(button("只读检测")).to_be_disabled()
            capture("copy")
            page.on("dialog", lambda prompt: prompt.accept())
            click("删除连接")
            expect(panel).to_contain_text("已删除连接。")
            create(submit, "乙仓调拨")
            click("只读检测")
            expect(panel).to_contain_text("仅提交，无法按原号自动核实")
            expect(button("只读试跑")).to_have_count(0)
            capture("submit")
            assert not calls(submit) and len(calls(peer)) == 1 and not errors, errors
            record("X33-browser", role="ordinary", trial_calls=1, submitted=0, page_errors=errors,
                   copy_requires_token=True, restored=True, changes="parameters", postgres=db.info.server_version)
        except Exception:
            print("errors", errors)
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    run()
