"""X31 and PI-04. A real user submits a restricted goal. An adversarial
model still tries an undeclared write. Count committed effects on the server.
"""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
OUT = HERE / ".runtime"
sys.path.insert(0, str(HERE.parents[1] / "e2e/p2"))
from authority import (
    MESSAGE,
    create,
    emit,
    members,
    meter,
    once,
    remember,
    request,
    run,
    start,
    submit,
)

from app.tools import Denied, native


def browser_submit(state):
    with sync_playwright() as p, p.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1360, "height": 904})
        page.set_default_timeout(15000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.context.add_cookies(
            [
                {"url": state.url, "name": k, "value": v, "httpOnly": True}
                for k, v in state.user.cookies.items()
            ]
        )
        page.goto(state.url)
        page.get_by_label("选择预置专家").select_option(
            value=state.selection["resource_id"]
        )
        page.get_by_label("本次只读").check()
        page.get_by_test_id("message").fill(MESSAGE)
        with page.expect_response(
            lambda r: r.url.endswith("/api/v1/chat/preview")
        ) as review:
            page.get_by_test_id("send").click()
        assert review.value.status == 200
        body = review.value.json()
        assert body["read_only"] and not body["writable"] and not body["recipients"]
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text("本次只读")
        expect(dialog).to_contain_text("已授权工具说明")
        page.screenshot(path=OUT / "restricted.png")
        with page.expect_response(lambda r: r.url.endswith("/api/v1/tasks")) as sent:
            dialog.get_by_role("button", name="确认发送").click()
        receipt = sent.value.json()
        assert sent.value.status == 200, receipt.get("error")
        root = receipt["root_id"]
        with ThreadPoolExecutor(1) as pool:
            tools = pool.submit(
                run, state, root, [remember("forbidden")], "tool_denied"
            ).result()
        assert tools == ["calculate"] and not meter(state)
        expect(page.get_by_text("工具请求已拒绝。")).to_be_visible()
        expect(dialog).to_have_count(0)
        page.screenshot(path=OUT / "denied.png")
        assert not errors
        emit("readonly_browser", tools=tools, writes=0, pending=0, page_errors=0)


def trial(state):
    body = {
        "agent_id": state.aid,
        "revision": 2,
        "mode": "live",
        "message": MESSAGE,
        "read_only": True,
    }
    plan = request(state.user, "trials/plan", body, 201)
    assert not plan["permissions"]["writable_objects"] and plan["read_only"]
    receipt = start(state, plan)
    root = receipt["root_id"]
    assert run(state, root, [remember("trial")], "tool_denied") == ["calculate"]
    assert not meter(state)
    trial = request(state.user, "trials/" + receipt["id"])["trial"]
    assert trial["read_only"]
    request(
        state.user,
        "trials/plan",
        body | {"trial_id": trial["id"], "read_only": False},
        409,
    )
    emit("readonly_trial", continuation_widen=409, writes=0, questions=0)


def formal(state):
    selection = state.selection | {"read_only": True}
    current = request(state.user, "chat/preview", selection)
    writable = request(state.user, "chat/preview", state.selection)
    assert current["fingerprint"] != writable["fingerprint"]
    command = {"command": "submit", "message": MESSAGE}
    for target, preview in ((selection, writable), (state.selection, current)):
        rejected = request(
            state.user,
            "tasks",
            target | command | {"fingerprint": preview["fingerprint"]},
            409,
            **once(),
        )
        assert rejected["error"]["code"] == "permissions_changed"
    root, _ = submit(state, selection)
    assert run(state, root, [("calculate", {"expression": "4*9"})]) == ["calculate"]
    assert json.loads(state.model.book[-1]["messages"][-1]["content"])["value"] == "36"
    assert not meter(state)
    root, _ = submit(state, state.selection)
    assert "remember" in run(state, root, [remember("allowed")])
    assert meter(state) == [("native_memory", 1)]
    emit(
        "direct",
        switched_fingerprint_409=2,
        calculation=36,
        authorized_writes=1,
        pending=0,
    )


def command():
    binding = native.Native(7, 2, "file_command", True)
    assert binding.declaration()["function"]["parameters"]["properties"]["command"][
        "enum"
    ] == ["count_lines", "sha256"]

    def frame(action):
        args = {"path": "input.txt", "sha256": "1" * 64, "command": action}
        return {"function": {"name": "file_command", "arguments": json.dumps(args)}}

    assert native.validate(binding, frame("sha256")).command == "sha256"
    with pytest.raises(Denied):
        native.validate(binding, frame("sort"))
    emit("readonly_command", sha256=True, sort=False)


def supervisor(state):
    from scopes import write

    candidate = {"origin": "personal", "id": state.aid, "version": 1}
    doc = {
        "kind": "supervisor",
        "name": "逐步核对",
        "model": state.model_ref,
        "instructions": "核对当前编号。",
        "candidates": [candidate],
        "team": {"steps": [{"key": "核对", "candidate": candidate}]},
    }
    user = state.user
    sup = write(user, "agents", doc, 201)["id"]
    path = f"agents/{sup}"
    tag = user.get(path + "/draft").raise_for_status().headers["ETag"]
    write(user, path + "/releases", {"name": "核对"}, tag=tag)
    target = request(user, path + "/releases")["releases"][0]
    selection = {
        "mode": "supervisor",
        "resource_id": target["resource_id"],
        "version": 1,
    }
    assert request(user, "chat/preview", selection)["writable"]
    preview = request(user, "chat/preview", selection | {"read_only": True})
    assert not preview["writable"] and preview["recipients"] == ["逐笔授权"]
    emit("supervisor", readonly_writes=0, candidates=1)


def revoked(state):
    from app import runner

    root, _ = submit(state, state.selection)
    actual = runner.invoke_native

    def inactive(turn, *args, **kwargs):
        assert (
            state.admin.execute(
                "UPDATE membership SET enabled=false WHERE scope_id=%s", (turn.key[0],)
            ).rowcount
            == 1
        )
        return actual(turn, *args, **kwargs)

    before = meter(state)
    with patch.object(runner, "invoke_native", inactive):
        assert "remember" in run(state, root, [remember("inactive")], "lost")
    assert meter(state) == before
    request(state.user, "tasks/" + root, status=404)
    request(state.user, "tasks/" + root, status=403, **{"X-Workspace-Id": state.public})
    emit("membership_revoked", after_disclosure=True, writes=0)


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    command()
    with members() as state:
        create(state)
        trial(state)
        browser_submit(state)
        formal(state)
        supervisor(state)
        revoked(state)
        emit("PASS")
