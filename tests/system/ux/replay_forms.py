"""Run against a Vite build with all HTTP traffic intercepted by Playwright."""

import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

HOME = "http://127.0.0.1/"
SIZES = [(1024, 768), (1280, 720), (1366, 768), (1440, 900), (1536, 864), (390, 844)]
MODELS = {
    "manage": True,
    "providers": [{"id": "1", "label": "Test"}],
    "models": [
        {"id": "1", "version": 1, "model": "A", "status": "published"},
        {"id": "2", "version": 1, "model": "B", "status": "verified"},
    ],
}


def intercept(page, build):
    responses = {
        "system/info": {"setup_state": "ready"},
        "auth/me": {
            "principal_id": "2", "workspace_id": "1", "org_id": "1", "role": "owner",
            "workspaces": [{"workspace_id": "1", "kind": "public"}],
            "managed_workspace_ids": ["1"], "email": "a@example.com",
        },
        "auth/registration": {"mode": "open"},
        "tasks/3/replay": {
            "upper": "10",
            "events": [
                {"id": str(i), "at": f"2026-12-29T13:00:{i:02}Z", "kind": "task.started"}
                for i in range(1, 11)
            ],
        },
        "space-models": MODELS,
        "conversations": {"recent": []},
        "chat/targets": {"items": []},
        "settings": {"send_mode": "enter", "prompts": []},
        "questions": {"questions": []},
    }

    def serve(route):
        url = urlsplit(route.request.url)
        if url.path == "/":
            if parse_qs(url.query).get("task") == ["3"]:
                return route.fulfill(body="Task destination", content_type="text/html")
            return route.fulfill(path=build / "index.html")
        if url.path.startswith("/assets/"):
            return route.fulfill(path=build / "assets" / Path(url.path).name)
        path = url.path.removeprefix("/api/v1/")
        if path == "tasks/3/replay/frame":
            at = parse_qs(url.query)["at"][0]
            attempt = {
                "task_id": "3", "state": "running", "name": "Test", "revision_no": 1,
                "attempt_no": 1, "message": "长事件\n" * (120 if at == "2" else 1),
            }
            return route.fulfill(json={
                "at": at, "attempts": [] if at == "0" else [attempt],
                "edges": [], "results": [], "files": [], "candidates": [],
            })
        if path in responses:
            data = responses[path]
            return route.fulfill(status=data.get("status", 200), json=data)
        return route.fulfill(status=404)

    page.route("**/*", serve)
    return responses


def replay(page):
    link = page.get_by_role("link", name="返回对话")
    frame = page.get_by_test_id("replay-frame")
    play = page.get_by_role("button", name="播放")
    step = page.get_by_role("button", name="下一步")
    timeline = page.get_by_role("slider", name="时间线")
    for width, height in SIZES:
        page.set_viewport_size({"width": width, "height": height})
        for stop, keyboard in [(0, False), (2, False), (10, False), (0, True)]:
            page.goto(HOME + "?replay=3")
            expect(frame).to_have_attribute("data-at", "0")
            positions = [control.bounding_box() for control in (play, step, timeline)]
            for i in range(1, stop + 1):
                step.click()
                expect(frame).to_have_attribute("data-at", str(i))
                assert positions == [control.bounding_box() for control in (play, step, timeline)]
            if stop == 10:
                timeline.press("Home")
                expect(frame).to_have_attribute("data-at", "0")
                assert positions == [control.bounding_box() for control in (play, step, timeline)]
                timeline.press("End")
                expect(frame).to_have_attribute("data-at", "10")
            if keyboard:
                page.keyboard.press("Tab")
                expect(link).to_be_focused()
                assert link.evaluate("a => getComputedStyle(a).outlineStyle !== 'none'")
                page.keyboard.press("Enter")
            else:
                link.click()
            expect(page).to_have_url(HOME + "?task=3&view=task")


def contrast(button):
    def luminance(rgb):
        values = [int(x) / 255 for x in re.findall(r"\d+", rgb)]
        linear = [x / 12.92 if x <= .04045 else ((x + .055) / 1.055) ** 2.4 for x in values]
        return sum(x * weight for x, weight in zip(linear, (.2126, .7152, .0722)))

    colors = button.evaluate("b => [getComputedStyle(b).color, getComputedStyle(b).backgroundColor]")
    low, high = sorted(map(luminance, colors))
    assert (high + .05) / (low + .05) >= 4.5, colors


def buttons(page):
    def check(name):
        button = page.get_by_role("button", name=name, exact=True)
        page.mouse.move(0, 0)
        contrast(button)
        button.focus()
        page.keyboard.press("Shift+Tab")
        page.keyboard.press("Tab")
        expect(button).to_be_focused()
        assert button.evaluate("b => getComputedStyle(b).outlineStyle !== 'none'")
        button.hover()
        contrast(button)

    page.set_viewport_size({"width": 1280, "height": 720})
    page.goto(HOME)
    page.locator("aside summary", has_text="空间管理").click()
    page.get_by_role("button", name="空间模型", exact=True).click()
    check("发布模型")
    check("绑定测试专家")
    pending = []
    page.route("**/api/v1/space-models", pending.append, times=1)
    page.get_by_role("button", name="刷新列表").click()
    for name in ("发布模型", "绑定测试专家"):
        button = page.get_by_role("button", name=name)
        expect(button).to_be_disabled()
        contrast(button)
    pending.pop().fulfill(json=MODELS)
    expect(button).to_be_enabled()
    page.keyboard.press("Escape")
    page.locator("aside summary", has_text="个人偏好").click()
    page.get_by_role("button", name="个人设置").click()
    page.get_by_role("button", name="新建提示词").click()
    save = page.get_by_role("button", name="保存提示词")
    expect(save).to_be_disabled()
    contrast(save)
    page.locator("#prompt-name").fill("Title")
    page.locator("#prompt-body").fill("Body")
    check("保存提示词")


def register(page, responses):
    responses["auth/me"] = {"status": 401, "error": {"code": "unauthenticated", "message": "登录"}}
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(HOME)
    page.get_by_role("button", name="注册新账号").click()
    email = page.get_by_test_id("email")
    email.fill("u@example.com")
    page.get_by_test_id("password").fill("abc")
    for code, field in [("invalid_password", "password"), ("invite_required", "invite-token")]:
        responses["auth/register"] = {
            "status": 422, "error": {"code": code, "message": "请修改此字段", "request_id": "123"},
        }
        page.get_by_role("button", name="注册并登录").click()
        target = page.get_by_test_id(field)
        expect(page.get_by_test_id("error")).to_be_visible()
        expect(target).to_be_focused()
        expect(target).to_have_attribute("aria-invalid", "true")
        expect(target).to_have_accessible_description("请修改此字段")
        page.keyboard.type("12345678")
        expect(page.get_by_test_id("error")).to_have_count(0)
        expect(target).not_to_have_attribute("aria-invalid", "true")
        expect(email).to_have_value("u@example.com")


if __name__ == "__main__":
    build = Path(sys.argv[1] if len(sys.argv) > 1 else "web/dist").resolve()
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(reduced_motion="reduce")
        responses = intercept(page, build)
        replay(page)
        buttons(page)
        register(page, responses)
        print("Replay controls, return links, button contrast and registration focus passed.")
