"""Normal-member acceptance from ZIP import through private trial and formal execution."""

import asyncio
import base64
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "P2-14/web"))
from management import click, session
from scopes import emit, lab, queue, request
from versions import environment

from app.sandbox import Handle, _owner

NAME = "归档校对"
NOTE = "Private fixture instructions"


def post(page, suffix, button):
    with page.expect_response(
        lambda r: r.url.endswith(suffix) and r.request.method == "POST"
    ) as sent:
        button.click()
    assert sent.value.ok, (sent.value.status, suffix)
    return sent.value.json()


def packages(page):
    group = page.locator("aside summary", has_text="个人偏好")
    if not group.evaluate("el => el.parentElement.open"):
        group.click()
    click(page, "个人能力包")
    dialog = page.get_by_role("dialog", name="个人能力包")
    click(dialog, "从 ZIP 安装")
    dialog.get_by_label("ZIP 文件").set_input_files(
        {
            "name": "notes.zip",
            "mimeType": "application/zip",
            "buffer": base64.b64decode(lab.integration.skill_zip()["content"]),
        }
    )
    click(dialog, "预览 Skill")
    dialog.get_by_label("加载方式").select_option("preload")
    click(dialog, "安装 Skill")
    item = dialog.get_by_role("listitem").filter(has_text="note")
    expect(item).to_contain_text("版本 1")
    click(dialog, "关闭能力包")
    click(page, "智能体中心")
    center = page.locator("dialog.agent-center[open]").first
    click(center, "新建智能体")
    center.get_by_label("名称", exact=True).fill(NAME)
    click(center, "资源与限制")
    center.get_by_label("模型", exact=True).select_option(index=1)
    select = center.get_by_label("添加工具", exact=True)
    for name in ("remember", "recall", "history", "file_list", "inbox"):
        select.select_option("native:" + name)
    control = center.get_by_label("添加Skill", exact=True)
    entry = control.locator("option").filter(has_text="note")
    control.select_option(entry.get_attribute("value"))
    click(center, "保存草稿")
    expect(center.get_by_text("已保存草稿", exact=True)).to_be_visible()
    return center


def drive(state, ticket, expected="done"):
    grant = queue.check(state.db, ticket.holder, ticket)
    assert grant
    handle = Handle(
        owner=_owner(ticket, grant),
        holder=ticket.holder,
        epoch=ticket.offer.lease_epoch,
        allocation=uuid4(),
    ).model_dump(mode="json")
    with lab.integration.agent_process(state.db, ticket) as guest:
        call = guest.call

        def adapter(op, **kwargs):
            if op == "open":
                _, meta = call(op, **kwargs)
                return handle, meta
            if "handle" in kwargs:
                assert kwargs["handle"] == handle
                kwargs["handle"] = "fixture"
            if op == "files":
                assert kwargs["operation"] == "list"
                return {"files": []}
            return call(op, **kwargs)

        with patch.object(guest, "call", adapter):
            result = asyncio.run(
                lab.runner.execute(
                    guest,
                    state.db,
                    state.gateway,
                    state.store,
                    ticket,
                )
            )
            assert result == expected, result
            return result


def execute(state, holder, trial):
    offer = queue.scan(state.db, holder)
    assert offer
    ticket = queue.claim(state.db, holder, offer, timedelta(seconds=180))
    assert ticket and queue.apply(state.db, holder, ticket, "start")
    calls = (
        ["remember"]
        if trial
        else ["remember", "recall", "history", "inbox", "file_list"]
    )
    received = []
    identity = "trial" if trial else "formal"
    original = lab.Handler.reply

    def responder(self):
        if self.path == "/tokenize":
            return original(self)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        generation = uuid4().hex
        state.model.book.append({"body": body, "provider": generation})
        self.send_response(200)
        self.send_header("X-Request-ID", generation)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        stream = body["stream"]
        assert self.authorized() and NOTE in str(body)
        latest = body["messages"][-1]
        if latest["role"] == "tool":
            received.append(latest["content"])
        n = len(received)
        call = None
        if n < len(calls):
            name = calls[n]
            args = (
                {"key": "unit", "value": identity, "expected_version": 0}
                if name == "remember"
                else {"key": "unit"}
                if name == "recall"
                else {}
            )
            call = {
                "name": name, "arguments": json.dumps(args), "call_id": f"{identity}_{n}"
            }
        lab.original_chat(
            self, generation, "完成归档" if call is None else "正在核对。", call, stream
        )

    with (
        patch.object(lab.Handler, "reply", responder),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        pool.submit(drive, state, ticket).result(timeout=180)
    assert len(received) == len(calls), received
    assert all('"error"' not in msg for msg in received), received
    if not trial:
        assert "formal" in received[1] and "trial" not in received[1]
        assert "messages" in received[2] and "questions" in received[3]
        assert "核对.txt" in received[-1] or "\\u6838" in received[-1]
    emit(identity, tools=calls, model_posts=len(calls) + 1, skill=True)
    return str(offer.message.root_id)


def flow(state, page, out):
    holder = lab.dual.slot(state.admin)
    center = packages(page)
    click(center, "试跑")
    trial = page.get_by_role("dialog", name="草稿试跑")
    click(trial, "真实试跑")
    trial.get_by_label("试跑输入").fill("核对试跑专用记忆。")
    plan = post(page, "/trials/plan", trial.get_by_role("button", name="核对本次权限"))
    assert plan["permissions"]["writable_objects"] == ["本次试跑的独立记忆"]
    trial.screenshot(path=out / "trial.png")
    post(page, "/trials", trial.get_by_role("button", name="开始真实试跑"))
    trial_root = execute(state, holder, True)
    expect(trial.get_by_text("完成归档", exact=True)).to_be_visible(timeout=20000)
    assert not request(state.user, "conversations")["recent"]
    click(trial, "关闭试跑")
    click(center, "版本")
    center.get_by_label("版本名称").fill("成员首版")
    click(center, "发布版本")
    expect(center.get_by_text("已发布版本", exact=True)).to_be_visible()
    click(center, "关闭智能体中心")
    click(page, "直接点名")
    picker = page.get_by_role("dialog", name="选择对话目标")
    picker.get_by_role("button", name=NAME).click()
    click(picker, "确定")
    page.get_by_label("选择附件").set_input_files(
        {"name": "核对.txt", "mimeType": "text/plain", "buffer": b"monthly report"}
    )
    expect(page.get_by_role("button", name="移除 核对.txt")).to_be_enabled()
    page.get_by_test_id("message").fill("核对文件和个人记忆。")
    preview = post(page, "/chat/preview", page.get_by_test_id("send"))
    assert "本人的专家记忆" in preview["writable"]
    page.get_by_role("dialog", name="确认发送范围").screenshot(path=out / "review.png")
    receipt = post(
        page, "/tasks", page.get_by_role("button", name="确认发送", exact=True)
    )
    root = execute(state, holder, False)
    assert root == receipt["root_id"] and root != trial_root
    expect(page.get_by_test_id("dialogue")).to_have_attribute(
        "data-state", "done", timeout=25000
    )
    page.reload()
    expect(page.get_by_test_id("dialogue")).to_have_attribute(
        "data-state", "done", timeout=25000
    )
    user = state.user
    task = "tasks/" + root
    assert request(user, task)["answer"] == "完成归档"
    assert request(user, task + "/memory")["items"][0]["value"] == "formal"
    assert request(user, task + "/memory/history")["items"][0]["answer"] == "完成归档"
    assert request(user, "usage")["total"]["calls"] == 6
    assert request(user, "usage?account=trial")["total"]["calls"] == 2
    (node,) = request(user, task + "/graph")["nodes"]
    assert len(node["attempts"][0]["tools"]) == 5
    (source,) = request(user, "files?root_id=" + root)["items"]
    link = f"files/{root}/{source['file_id']}/1/download"
    assert user.get(link).content == b"monthly report"
    assert state.admin.execute(
        "SELECT count(*), count(distinct request_id) FROM model_call WHERE task_id IS NOT NULL"
    ).fetchone() == (8, 8)
    assert len(state.model.book) == 8
    assert user.delete("conversations/" + receipt["conversation_id"]).status_code == 204
    for path in (
        task,
        task + "/memory",
        task + "/memory/history",
        task + "/graph",
        link,
        "task-messages?root_id=" + root,
    ):
        request(user, path, status=404)
    assert not request(user, task + "/results")["items"]
    assert not request(user, "conversations")["recent"]
    emit(
        "clean",
        denied=6,
        result_refs=0,
        reopened=True,
        trial_posts=2,
        formal_posts=6,
        distinct=8,
    )


def main(tag):
    out = HERE / ".runtime" / tag
    out.mkdir(parents=True, exist_ok=True)
    with (
        environment() as state,
        sync_playwright() as pw,
        pw.chromium.launch() as browser,
    ):
        state.model.book.clear()
        page = session(state, browser, state.user)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        try:
            flow(state, page, out)
            assert not errors, errors
        except Exception:
            page.screenshot(path=out / "failure.png")
            raise
    emit("PASS")


if __name__ == "__main__":
    main(sys.argv[1])
