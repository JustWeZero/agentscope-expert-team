"""Public package mapping shown in Chromium against an independent MCP service."""

import json
import logging
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter_ns
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / name) for name in ("docs/verification/p4", "tests/P2-14/web")]
from entries import business, emit, execute, lab, members, release, request, targets, warehouse, write
from management import click, session
from personal import install_package

OUT = ROOT / ".runtime/shared-package"
NAME = "个人乙仓"
EXPERT = "库存核对"
TOOL = "stock_agent"
MESSAGE = '{"date":"2026-12-01"}'
PACKAGES = "settings/capabilities"


def own_package(user):
    return next(p for p in request(user, PACKAGES)["packages"] if p["can_manage"] and p["name"] == NAME)


def catalog(state, peer, version):
    options = request(state.user, "agents")["options"]
    assert peer.token not in str(options) and "WAREHOUSE_TOKEN" not in str(options)
    ids = [own_package(u)["package_id"] for u in (state.owner, state.user, state.third)]
    assert len(set(ids)) == 3
    expected = [
        dict(origin=origin, workspace_id=state.public, package_id=pid, package_name=NAME,
             tool=TOOL, version=version if pid == ids[0] else 1)
        for pid, origin in zip(ids, ("shared", "personal", "shared"), strict=True)
    ]
    def listing(group):
        rows = [o for o in options[group] if o.get("package_source", {}).get("tool") == TOOL]
        assert [o["package_source"] for o in rows] == expected
        assert len({o["label"] for o in rows}) == 3
        return rows

    choices = listing("connections")
    assert [o["label"] for o in listing("tools")] == [o["label"] for o in choices]
    assert all(o["ref"]["origin"] == "personal" for o in choices)
    emit("same-name", version=version, labels=[o["label"] for o in choices])
    return choices


def mapping(page, peer, original):
    click(page, "智能体中心")
    editor = page.locator("dialog.agent-center[open]")
    click(editor, "新建智能体")
    click(editor, "外部专家")
    editor.get_by_label("名称", exact=True).fill(EXPERT)
    click(editor, "资源与限制")
    selector = editor.get_by_label("外部连接", exact=True)
    source = original["package_source"]
    label = f"空间共享 · {NAME} #{source['package_id']} · {TOOL}"
    choice = selector.locator("option").filter(has_text=label)
    selector.select_option(choice.get_attribute("value"))
    selected = selector.locator("option:checked")
    before = selected.inner_text()
    editor.screenshot(path=OUT / "before.png")
    offset = len(peer.events())
    start = perf_counter_ns()
    with page.expect_response("**/mcp-tools/map") as response:
        click(editor, "检测并绑定单项工具")
    assert response.value.status == 200
    expect(selected).to_contain_text("单项专家")
    after = selected.inner_text()
    elapsed = perf_counter_ns() - start
    editor.screenshot(path=OUT / "after.png")
    assert not business(peer)
    methods = [e["method"] for e in peer.events()[offset:]]
    assert methods == ["initialize", "notifications/initialized", "tools/list"]
    emit("map", before=before, after=after, calls=0, methods=methods, elapsed_ns=elapsed)
    assert before == label + " · 第 1 版"
    assert after == label + " · 单项专家 · 第 1 版"
    mapped = response.value.json()
    assert mapped["package_source"] == source and mapped["ref"]["origin"] == "package"
    assert peer.token not in str(mapped) and "WAREHOUSE_TOKEN" not in str(mapped)
    click(editor, "保存草稿")
    expect(editor.get_by_text("已保存草稿", exact=True)).to_be_visible()
    page.reload()
    click(page, "智能体中心")
    editor.get_by_role("button").filter(has_text=EXPERT).click()
    click(editor, "资源与限制")
    expect(selected).to_have_text(after)
    editor.screenshot(path=OUT / "reopened.png")
    click(editor, "版本")
    click(editor, "无工具预览")
    expect(editor.locator(".capability-preview")).to_contain_text(after)
    editor.get_by_label("版本名称").fill("只读查询")
    click(editor, "发布版本")
    expect(editor.get_by_text("已发布版本", exact=True)).to_be_visible()
    click(editor, "试跑")
    trial = page.get_by_role("dialog", name="草稿试跑")
    click(trial, "真实试跑")
    trial.get_by_label("试跑输入").fill(MESSAGE)
    with page.expect_response("**/trials/plan") as plan:
        click(trial, "核对本次权限")
    expect(trial.locator(".capability-preview")).to_contain_text(after)
    assert plan.value.json()["capability"]["package_source"] == source
    trial.screenshot(path=OUT / "trial.png")
    click(trial, "关闭试跑")
    click(editor, "关闭智能体中心")
    return mapped, after


def direct(state, page, peer, mapped, label):
    user = state.user
    catalog = request(user, "agents")
    assert mapped in catalog["options"]["connections"]
    candidate, = [c for c in catalog["options"]["candidates"]
                  if c["label"] == EXPERT and c["ref"]["version"] == 1]
    assert label in candidate["capabilities"]
    agent = candidate["ref"]["id"]
    draft = request(user, f"agents/{agent}/draft")
    assert draft["content"]["connection"] == mapped["ref"]
    click(page, "直接点名")
    picker = page.get_by_role("dialog", name="选择对话目标")
    picker.locator(".option").filter(has_text=EXPERT).click()
    click(picker, "确定")
    page.get_by_label("消息", exact=True).fill(MESSAGE)
    review = page.get_by_role("dialog", name="确认发送范围")
    with page.expect_response("**/chat/preview") as preview:
        click(page, "发送消息")
    expect(review).to_contain_text(label)
    assert preview.value.json()["capability"]["package_source"] == mapped["package_source"]
    assert not business(peer) and peer.token not in review.inner_text()
    review.screenshot(path=OUT / "direct.png")
    with page.expect_response(lambda r: r.url.endswith("/tasks") and r.request.method == "POST") as submitted:
        click(review, "确认发送")
    receipt = submitted.value.json()
    with ThreadPoolExecutor(1) as pool:
        pool.submit(execute, state, receipt).result()
    expect(page.get_by_text("stock-B-2026-12-01").first).to_be_visible()
    call, = business(peer)
    assert (call["tool"], call["subject"], call["arguments"]) == (TOOL, peer.subject, json.loads(MESSAGE))
    result = json.loads(request(user, "tasks/" + receipt["root_id"])["answer"])
    assert result == {"quantity": 12, "ref": call["ref"]}
    emit("direct", root=receipt["root_id"], event=call, result=result, label=label)
    return preview.value.request.post_data_json


def denied(user, path, status, body=None):
    response = request(user, path, body, status, **{"Idempotency-Key": uuid4().hex})
    return [status, response["error"]["code"]]


def revocation(state, peer, first, old_target):
    user = state.user
    package = own_package(state.owner)
    path = PACKAGES + "/" + package["package_id"]
    disabled = write(state.owner, path, dict(revision=package["revision"], enabled=False), method="PATCH")
    request(user, "chat/preview", old_target, 409)
    request(user, "mcp-tools/map", first["ref"], 409)
    enabled = write(state.owner, path, dict(revision=disabled["revision"], enabled=True), method="PATCH")
    published = request(state.owner, path + "/publish", dict(revision=enabled["revision"]))
    assert published["active_version"] == 2
    current, personal, other = catalog(state, peer, 2)
    request(user, "chat/preview", old_target, 409)
    request(user, "mcp-tools/map", first["ref"], 409)
    mapped = request(user, "mcp-tools/map", current["ref"])
    assert mapped["package_source"] == current["package_source"]
    for option in (personal, other):
        another = request(user, "mcp-tools/map", option["ref"])
        assert another["package_source"] == option["package_source"]
        assert another["label"] == option["label"] + " · 单项专家"
        assert another["ref"]["id"] != mapped["ref"]["id"]
    forged = personal["ref"] | {"package_source": current["package_source"]}
    request(user, "mcp-tools/map", forged, 422)
    agent, target = release(user, mapped["ref"], "第二版查询")
    preview = request(user, "chat/preview", target)
    assert preview["capability"]["package_source"] == current["package_source"]
    emit("republish", old_preview=409, old_mapping=409, new_source=current["package_source"])
    plan = request(user, "trials/plan", dict(agent_id=agent, revision=2, mode="live", message=MESSAGE), 201)
    submit = dict(**target, command="submit", message=MESSAGE, fingerprint=preview["fingerprint"])
    person = request(user, "auth/me")["principal_id"]
    assert state.owner.delete(f"spaces/{state.public}/members/{person}").status_code == 204
    checks = {
        "draft": denied(user, f"agents/{agent}/draft", 404),
        "map": denied(user, "mcp-tools/map", 409, current["ref"]),
        "preview": denied(user, "chat/preview", 409, target),
        "old_preview": denied(user, "tasks", 409, submit),
        "old_trial": denied(user, "trials", 404, dict(plan_id=plan["plan_id"], message=MESSAGE)),
    }
    assert len(business(peer)) == 1 and not state.model.book
    emit("revoked", checks=checks, additional_calls=0)


if __name__ == "__main__":
    logging.disable(logging.INFO)
    OUT.mkdir(parents=True, exist_ok=True)
    with members() as state, warehouse() as peer, targets(peer):
        lab.dual.slot(state.admin)
        request(state.third, "auth/register", state.accounts["third"], 201)
        request(state.third, "auth/workspace", {"workspace_id": state.public})
        install_package(state.owner, peer)
        install_package(state.user, peer)
        install_package(state.third, peer)
        original = catalog(state, peer, 1)[0]
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = session(state, browser, state.user)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            mapped, label = mapping(page, peer, original)
            old_target = direct(state, page, peer, mapped, label)
            assert not errors
            emit("browser", chromium=browser.version, errors=len(errors))
        revocation(state, peer, original, old_target)
        emit("F-PASS")
