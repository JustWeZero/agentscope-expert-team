"""Exercise the production personal model UI with two accounts and a loopback provider."""

import hashlib
import json
import os
import secrets
import sys
from pathlib import Path
from statistics import median
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "P1-16"), str(HERE / "protocol")]
import lab
from auth import credentials
from onsite import button, screenshot
from peer import MODEL, peer

lab.OUT = HERE / ".runtime"
HEADERS = {"X-Requested-With": "aet-web"}


def member(browser, url, name):
    page = browser.new_page()
    page.set_default_timeout(12000)
    signup = page.request.post(
        url + "/api/v1/auth/register", data=credentials(name), headers=HEADERS,
    )
    assert signup.status == 201 and signup.json()["role"] == "member"
    page.goto(url)
    expect(page.get_by_test_id("current-space")).to_have_text("公共空间")
    expect(page.get_by_role("button", name="个人模型", exact=True, include_hidden=True)).to_have_count(0)
    page.get_by_role("button", name="切换工作空间", exact=True).click()
    page.get_by_test_id("space-personal").click()
    expect(page.get_by_test_id("current-space")).to_have_text("个人空间")
    page.locator("aside summary", has_text="空间管理").click()
    return page


def measure(page, emit):
    times = []
    for trial in range(1, 6):
        page.evaluate("""() => {
            window.opening = null
            document.addEventListener('click', () => {
                const click = performance.now()
                function check() {
                    const target = document.querySelector('dialog.model-center[open] .tools .solid')
                    if (target && !target.disabled && target.checkVisibility()) {
                        window.opening = performance.now() - click
                    } else requestAnimationFrame(check)
                }
                requestAnimationFrame(check)
            }, {once: true, capture: true})
        }""")
        with page.expect_response("**/api/v1/models") as listing:
            button(page, "个人模型").click()
        response = listing.value
        assert response.status == 200 and response.json()["models"] == []
        page.wait_for_function("window.opening !== null")
        times.append(page.evaluate("window.opening"))
        emit("open", trial=trial, interaction_ms=times[-1],
             request_id=response.headers["x-request-id"])
        button(page, "关闭窗口").click()
    emit("open_summary", n=len(times), minimum=min(times), maximum=max(times), median=median(times))


def draft(page, secret, protocol, *, discover=False, output=None, revision=False):
    if not page.get_by_role("dialog").is_visible():
        button(page, "个人模型").click()
    button(page, "新建版本" if revision else "导入模型").click()
    key = page.get_by_label("访问密钥")
    expect(key).to_have_value("")
    key.fill("short")
    assert not key.evaluate("item => item.checkValidity()")
    key.fill(secret)
    if discover:
        with page.expect_response("**/models/discover") as result:
            button(page, "发现模型").click()
        assert result.value.status == 200 and secret not in result.value.text()
        page.get_by_label("已发现的模型").select_option(MODEL)
    elif revision:
        expect(page.get_by_label("模型 ID", exact=True)).to_have_value(MODEL)
    else:
        page.get_by_label("模型 ID", exact=True).fill(MODEL)
    page.get_by_label("调用协议").select_option(protocol)
    page.get_by_label("推理强度").select_option("off")
    page.get_by_label("温度").fill("0.2")
    page.get_by_label("上下文窗口").fill("16384")
    limit = page.get_by_label("最大输出")
    limit.fill("16385")
    assert not limit.evaluate("item => item.checkValidity()")
    limit.fill("1024")
    if output:
        screenshot(page, output, "import", mask=[key])
    with page.expect_response("**/api/v1/models") as result:
        button(page, "保存草稿").click()
    reply = result.value
    assert reply.status == 201, (reply.status, reply.headers["x-request-id"])
    assert secret not in reply.text()
    entry = reply.json()
    assert entry["model"] == MODEL and entry["status"] == "draft"
    assert entry["protocol"] == protocol and entry["stream"]
    assert entry["effort"] == "off" and entry["context_limit"] == 16384
    assert entry["temperature"] == 0.2 and entry["max_output_tokens"] == 1024
    expect(button(page, "验证模型")).to_be_enabled()
    expect(page.get_by_label("访问密钥")).to_have_count(0)
    return entry


def act(page, label, action, model, secret):
    with page.expect_response(f"**/models/{model['id']}/{action}", timeout=190000) as result:
        button(page, label).click()
    response = result.value
    assert response.status == 200, (action, response.status, response.headers["x-request-id"])
    assert response.request.post_data_json == {"version": model["version"]}
    assert secret not in response.text()
    expect(button(page, "刷新列表")).to_be_enabled()
    return response.json()


def publish(page, model, service, emit, *, lose_response=None):
    before = len(service.book)
    if lose_response:
        received = []

        def drop(route):
            response = route.fetch(timeout=180000)
            received.append(response)
            route.abort("connectionreset")

        page.route(f"**/models/{model['id']}/verify", drop, times=1)
        button(page, "验证模型").click()
        expect(page.get_by_role("alert")).to_contain_text("验证结果未确认", timeout=190000)
        expect(button(page, "发布模型")).to_have_count(0)
        expect(button(page, "验证模型")).to_have_count(0)
        screenshot(page, lose_response, "lost-response")
        assert len(received) == 1 and received[0].status == 200
        assert service.secret not in received[0].text()
        verified = received[0].json()
        emit("lost_response", request_id=received[0].headers["x-request-id"],
             server=verified["status"], page="unknown", automatic_resends=0)
        button(page, "刷新列表").click()
    else:
        verified = act(page, "验证模型", "verify", model, service.secret)
    assert verified["status"] == "verified", verified["status"]
    expect(page.get_by_text("验证通过", exact=True)).to_be_visible()
    released = act(page, "发布模型", "publish", verified, service.secret)
    assert released["status"] == "published"
    expect(page.get_by_text("已发布", exact=True)).to_be_visible()
    calls = service.book[before:]
    assert [call["second"] for call in calls] == [False, True]
    assert all(call["protocol"] == model["protocol"] and call["status"] == 200 for call in calls)
    assert service.secret not in page.content()
    assert service.secret not in page.evaluate("JSON.stringify([localStorage, sessionStorage])")
    emit("publish", protocol=model["protocol"], model_id=model["id"], version=model["version"],
         provider_requests=[call["provider"] for call in calls], credential_exposed=False)


def check(name):
    output = lab.OUT / name
    output.mkdir(parents=True)
    with (
        peer() as service,
        patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32), AET_MODEL_TARGETS=json.dumps([
            {"id": "local-vllm", "label": "本机验证", "base": service.base},
        ])),
        lab.environment(name) as (url, db, key, emit),
        lab.client(url) as owner,
        sync_playwright() as pw,
    ):
        assert owner.post("auth/setup", json=credentials("owner") | {"setup_key": key}).status_code == 201
        browser = pw.chromium.launch()
        emit("browser", chromium=browser.version, contexts=2,
             script_lf=hashlib.sha256(Path(__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest())
        service.context_limit = 16384
        first = member(browser, url, "first")
        second = member(browser, url, "second")
        measure(first, emit)
        secret_a = service.secret
        a = draft(first, secret_a, "chat", discover=True, output=output)
        secret_b = service.secret = secrets.token_hex(24)
        b = draft(second, secret_b, "responses")
        assert a["id"] != b["id"] and a["version"] == b["version"] == 1
        publish(second, b, service, emit, lose_response=output)
        service.secret = secret_a
        publish(first, a, service, emit)
        screenshot(first, output, "published")
        with first.expect_response("**/api/v1/models") as listing:
            button(first, "刷新列表").click()
        assert [item["id"] for item in listing.value.json()["models"]] == [a["id"]]
        assert secret_a not in listing.value.text() and secret_b not in listing.value.text()
        base = url + "/api/v1/models/"
        assert second.request.get(base + a["id"]).status == 404
        assert first.request.get(base + b["id"]).status == 404
        button(second, "关闭窗口").click()
        second.get_by_role("button", name="切换工作空间", exact=True).click()
        second.get_by_test_id("space-public").click()
        expect(second.get_by_test_id("current-space")).to_have_text("公共空间")
        expect(second.get_by_role("button", name="个人模型", exact=True, include_hidden=True)).to_have_count(0)
        assert second.request.get(base + b["id"]).status == 403
        denied = second.request.post(base + b["id"] + "/verify", data={"version": 1}, headers=HEADERS)
        assert denied.status == 403 and len(service.book) == 4
        emit("isolation", same_model=MODEL, distinct_ids=True, cross_account=[404, 404],
             public_detail=403, public_action=denied.status, new_calls=0)

        newer = draft(first, secret_a, "chat", revision=True)
        assert newer["version"] == 2
        service.scenario = "missing"
        before = len(service.book)
        broken = act(first, "验证模型", "verify", newer, secret_a)
        assert broken["status"] in ("unknown", "failed")
        expect(button(first, "发布模型")).to_have_count(0)
        expect(button(first, "验证模型")).to_have_count(0)
        expect(first.get_by_text("已发布", exact=True)).to_be_visible()
        screenshot(first, output, "failure")
        first.reload()
        group = first.locator("aside summary", has_text="空间管理")
        if not group.evaluate("el => el.parentElement.open"):
            group.click()
        button(first, "个人模型").click()
        expect(first.get_by_text("已发布", exact=True)).to_be_visible()
        assert len(service.book) == before + 1
        emit("incomplete", version=newer["version"], status=broken["status"],
             first_request=service.book[-1]["provider"], retries=0, original_still_published=True)
        first.on("dialog", lambda modal: modal.accept())
        published = first.get_by_role("listitem").filter(has_text="已发布")
        button(published, "停用").click()
        expect(first.get_by_text("已停用", exact=True)).to_be_visible()
        assert len(service.book) == before + 1
        emit("disabled", version=1, new_calls=0)
        browser.close()


if __name__ == "__main__":
    check(sys.argv[1])
