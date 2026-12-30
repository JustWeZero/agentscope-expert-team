"""Exercise draft recovery and sidebar navigation with an intercepted Vite build."""

import re
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from replay_forms import HOME, intercept

TEXT = "合同清单：甲方、乙方\n  请保留原文。"
FOLLOW_UP = "任务 #4 的追问"
EXAMPLES = [
    ("解释一个概念", "请用通俗的语言解释"),
    ("整理一段文字", "请整理下面的文字，提炼要点。"),
    ("帮我拟个计划", "请帮我制定一份计划，目标是"),
]


def button(page, name):
    return page.get_by_role("button", name=name, exact=True)


def fixtures(page, build):
    responses = intercept(page, build)
    user = responses["auth/me"]
    user["workspaces"].append({"workspace_id": "2", "kind": "personal"})

    def switch(route):
        user["workspace_id"] = route.request.post_data_json["workspace_id"]
        route.fulfill(json=user)

    page.route("**/api/v1/auth/workspace", switch)
    responses["auth/logout"] = {}
    responses["chat/targets"] = {"items": [
        {"resource_id": str(i), "version": 1, "name": f"专家 {i}", "kind": "native",
         "model_services": ["模型服务 · 测试"], "external_tools": [], "images": i == 8,
         "permissions": {"recipients": [], "writable_objects": [], "modalities": ["text"]}}
        for i in (8, 9)
    ]}
    responses["chat/attachments"] = {
        "name": "合同.txt", "file_id": "5", "version": 1, "draft_id": "7",
    }
    responses["jobs"] = {"jobs": []}
    responses["jobs/receipts"] = {"receipts": []}
    responses["tasks/4"] = responses["conversations/10"] = {
        "root_id": "4", "conversation_id": "10", "cursor": "5", "state": "done",
        "task": {"task_id": "4", "state": "done", "resource_id": "8", "version": 1},
        "message": "第一轮\n" * 20, "answer": "已完成", "history": [], "allowed_actions": [], "activity": [],
    }
    return responses


def sidebar(page, responses):
    recent = [
        {"root_id": str(i + 4), "conversation_id": str(i + 10), "title": f"对话 {i}", "state": "done"}
        for i in range(40)
    ]
    for width, height in [(1366, 768), (390, 844)]:
        page.set_viewport_size({"width": width, "height": height})
        positions = []
        for count in (1, 40):
            responses["conversations"]["recent"] = recent[:count]
            page.goto(HOME)
            expect(page.get_by_test_id("message")).to_be_editable()
            expect(button(page, "切换工作空间")).to_be_in_viewport(ratio=1)
            if width == 390:
                button(page, "打开菜单").click()
            expect(button(page, f"对话 {count - 1}")).to_be_visible()
            controls = [button(page, "切换空间"), page.get_by_test_id("logout")]
            for control in controls:
                expect(control).to_be_in_viewport(ratio=1)
            positions.append([control.bounding_box() for control in controls])
            if count == 40:
                button(page, "对话 39").scroll_into_view_if_needed()
                expect(button(page, "对话 0")).not_to_be_in_viewport()
                assert positions[-1] == [control.bounding_box() for control in controls]
            if width == 390:
                button(page, "关闭菜单").click()
        assert positions[0] == positions[1], positions


def examples(page):
    message = page.get_by_test_id("message")
    picker = page.get_by_label("选择附件")
    page.get_by_label("选择预置专家").select_option("8")
    expect(picker).to_have_attribute("accept", re.compile("image/png"))
    page.get_by_label("选择预置专家").select_option("9")
    expect(picker).not_to_have_attribute("accept", re.compile("image/png"))
    picker.set_input_files({"name": "图.png", "mimeType": "image/png", "buffer": b"image"})
    expect(page.get_by_role("alert")).to_contain_text("不支持图片")
    with page.expect_file_chooser() as chooser:
        button(page, "换文件").click()
    chooser.value.set_files({"name": "合同.txt", "mimeType": "text/plain", "buffer": b"draft"})
    expect(page.get_by_label("待发送附件")).to_contain_text("第 1 版")
    button(page, "移除 合同.txt").click()
    page.get_by_label("思考强度").select_option("high")
    page.get_by_label("本次只读").check()
    files = page.get_by_label("待发送附件")
    for original, attached in [("", False), (TEXT, False), (TEXT, True)]:
        message.fill(original)
        if attached:
            page.get_by_label("选择附件").set_input_files({
                "name": "合同.txt", "mimeType": "text/plain", "buffer": b"draft",
            })
            expect(files).to_contain_text("第 1 版")
        for name, prefix in EXAMPLES:
            message.evaluate("e => e.setSelectionRange(1, 4)")
            button(page, name).click()
            expect(message).to_have_value(prefix + ("\n" + original if original else ""))
            expect(message).to_be_focused()
            if name == "整理一段文字":
                message.press("Control+z")
            else:
                button(page, "撤销示例").click()
            expect(message).to_have_value(original)
            expect(message).to_be_focused()
            if original:
                assert message.evaluate("e => [e.selectionStart, e.selectionEnd]") == [1, 4]
            if attached:
                expect(files).to_contain_text("合同.txt")


def recovery(page, responses):
    message = page.get_by_test_id("message")
    files = page.get_by_label("待发送附件")

    def restored():
        expect(message).to_have_value(TEXT)
        expect(message).to_be_focused()
        expect(page.get_by_label("选择预置专家")).to_have_value("9")
        expect(page.get_by_label("本次只读")).to_be_checked()
        expect(page.get_by_label("思考强度")).to_have_value("high")
        expect(files).to_contain_text("合同.txt")
        expect(page.get_by_test_id("send")).to_be_enabled()

    for _ in range(2):
        button(page, "开始新对话").click()
        restored()
    button(page, "打开菜单").click()
    button(page, "新对话").click()
    expect(page.locator("aside")).to_be_hidden()
    restored()
    button(page, "打开菜单").click()
    stream = "**/api/v1/conversations/10/stream*"
    page.route(stream, lambda route: route.abort())
    with page.expect_request(stream):
        button(page, "对话 0").click()
    expect(page.get_by_test_id("answer")).to_be_in_viewport()
    expect(button(page, "复制原文")).to_be_in_viewport()
    expect(message).to_have_value("")
    expect(files).to_have_count(0)
    expect(page.get_by_label("本次只读")).not_to_be_checked()
    with page.expect_request(stream):
        message.fill(FOLLOW_UP)
    expect(page.get_by_test_id("send")).to_be_enabled()
    button(page, "选择对话目标").click()
    page.locator("dialog[open] .option", has_text="专家 9").click()
    button(page, "另开对话").click()
    expect(message).to_have_value(FOLLOW_UP)
    page.reload()
    expect(page.get_by_label("选择预置专家")).to_have_value("9")
    expect(message).to_have_value(FOLLOW_UP)
    expect(files).to_have_count(0)
    page.go_back()
    expect(message).to_have_value(FOLLOW_UP)
    button(page, "开始新对话").click()
    restored()
    page.go_back()
    expect(message).to_have_value(FOLLOW_UP)
    expect(message).to_be_focused()
    page.reload()
    expect(message).to_have_value(FOLLOW_UP)
    page.go_forward()
    restored()

    pending = []
    page.route("**/api/v1/chat/targets", pending.append, times=1)
    with page.expect_request("**/api/v1/chat/targets"):
        page.reload()
    expect(message).not_to_be_editable()
    pending.pop().fulfill(json=responses["chat/targets"])
    restored()

    button(page, "切换工作空间").click()
    page.get_by_test_id("space-personal").click()
    expect(page.get_by_test_id("active-workspace")).to_contain_text("个人空间")
    expect(message).to_be_editable()
    expect(message).to_have_value("")
    expect(files).to_have_count(0)
    message.fill("个人草稿")
    page.reload()
    expect(message).to_have_value("个人草稿")
    button(page, "切换工作空间").click()
    page.get_by_test_id("space-public").click()
    restored()

    responses["chat/targets"]["items"].pop()
    page.reload()
    expect(message).to_have_value(TEXT)
    expect(files).to_contain_text("合同.txt")
    expect(files.get_by_role("alert")).to_contain_text("原目标不可用，请选择目标后重新添加")
    expect(page.get_by_test_id("send")).to_be_disabled()
    button(page, "打开菜单").click()
    page.get_by_test_id("logout").click()
    expect(page.get_by_test_id("email")).to_be_visible()
    assert not page.evaluate("Object.keys(sessionStorage).some(k => k.startsWith('aet.composer.'))")
    responses["auth/login"] = responses["auth/me"] = {
        **responses["auth/me"], "principal_id": "3", "email": "b@example.com",
    }
    page.get_by_test_id("email").fill("b@example.com")
    page.get_by_test_id("password").fill("mock-login")
    page.get_by_test_id("submit").click()
    expect(message).to_be_editable()
    expect(message).to_have_value("")
    expect(files).to_have_count(0)


if __name__ == "__main__":
    build = Path(sys.argv[1] if len(sys.argv) > 1 else "web/dist").resolve()
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(reduced_motion="reduce")
        errors = []
        page.on("pageerror", errors.append)

        def check_request(request):
            if request.method == "POST" and request.url.endswith(("/tasks", "/chat/preview")):
                errors.append(request.url)

        page.on("request", check_request)
        responses = fixtures(page, build)
        sidebar(page, responses)
        examples(page)
        recovery(page, responses)
        assert not errors, errors
        print("Examples, draft recovery, workspace isolation, sidebar and logout passed.")
