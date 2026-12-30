"""Time the existing P1-22 MCP discovery interaction on both revisions."""

import json
import os
import subprocess
import sys
from pathlib import Path
from statistics import median
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT), str(HERE.parent / "P1-18"), str(HERE.parent / "P1-22")]
from cross_revocation import check, credentials, environment, lab, record
from protocol import endpoint


def observe(app, methods):
    async def trace(scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            return await app(scope, receive, send)
        body = bytearray()

        async def read():
            message = await receive()
            if message["type"] == "http.request":
                body.extend(message.get("body", b""))
                if not message.get("more_body"):
                    methods.append(json.loads(body)["method"])
            return message

        await app(scope, read, send)

    return trace


def measure(page, button, methods, calls):
    methods.clear()
    button.evaluate("""button => {
        window.measurement = null
        button.addEventListener('click', () => {
            const start = performance.now()
            const dialog = button.closest('dialog')
            const observer = new MutationObserver(() => {
                const checkbox = dialog.querySelector('input[type=checkbox]')
                if (checkbox?.checked && !checkbox.matches(":disabled") && checkbox.getClientRects().length) {
                    window.measurement = performance.now() - start
                    observer.disconnect()
                }
            })
            observer.observe(dialog, {childList: true, attributes: true, subtree: true})
        }, {once:true})
    }""")
    with page.expect_response("**/api/v1/settings/capabilities/preview/remote") as sent:
        button.click()
    response = sent.value
    assert response.status == 200, response.status
    assert [item["name"] for item in response.json()["tools"]] == ["lookup"]
    expect(page.get_by_label("lookup", exact=True)).to_be_checked()
    elapsed = page.evaluate("window.measurement")
    assert elapsed > 0 and not calls
    assert methods == ["initialize", "notifications/initialized", "tools/list"], methods
    record("preview", request_id=response.headers["x-request-id"], status=response.status,
           ms=round(elapsed, 2), methods=methods, business=len(calls))
    return elapsed


def run():
    assert __debug__ and (ROOT / "web/dist/index.html").is_file()
    calls, methods = [], []
    with (
        endpoint(calls, lambda app: observe(app, methods)) as remote,
        patch.dict(os.environ, AET_MCP_ENDPOINTS=remote),
        environment() as (url, _, key),
        lab.client(url) as api,
        sync_playwright() as play,
    ):
        check(api.post("auth/setup", json=credentials("owner") | {"setup_key": key}), 201)
        member = credentials("member")
        check(api.post("auth/register", json=member), 201)
        browser = play.chromium.launch(args=["--disable-background-networking"])
        record("versions", head=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
               chromium=browser.version, python=sys.version.split()[0])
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
        dialog.get_by_role("button", name="MCP 服务", exact=True).click()
        dialog.get_by_label("已登记的 MCP 地址").fill(remote)
        button = dialog.get_by_role("button", name="预览", exact=True)
        cold = measure(page, button, methods, calls)
        warm = []
        for _ in range(5):
            dialog.get_by_role("button", name="返回修改", exact=True).click()
            warm.append(measure(page, button, methods, calls))
        browser.close()
        record("summary", first_ms=round(cold, 2), repeat_count=len(warm),
               median_ms=round(median(warm), 2), range_ms=[round(min(warm), 2), round(max(warm), 2)],
               business=len(calls))


if __name__ == "__main__":
    run()
