"""Select a published A2A skill in both Chromium supervisor editors, without dispatch."""

import json
import os
import secrets
import sys
from pathlib import Path
from unittest.mock import patch

import connection_ui
from connection_ui import button, credentials, environment, expect, lab, login, peer, record, sync_playwright

HERE = Path(__file__).resolve().parent
OUT = HERE / ".runtime/editor"
sys.path.insert(0, str(HERE.parent / "P2-05/images"))
from bindings import peer as model_probe, publish_model, request


def center(page, shared):
    button(page, "智能体中心").click()
    panel = page.locator("dialog.agent-center[open]")
    if shared:
        button(panel, "空间管理").click()
        expect(button(panel, "新建空间智能体")).to_be_enabled()
    else:
        expect(button(panel, "新建智能体")).to_be_enabled()
    return panel


def verify_step(content, candidate, name):
    assert content["candidates"] == [candidate]
    step, = content["team"]["steps"]
    assert step["candidate"] == candidate and step["key"] == name
    assert step["allowed_tools"] == ["stock"]
    assert step["input_fields"] == ["date"] and step["output_fields"] == ["quantity"]


def worker_preview(page, worker, origin):
    panel = center(page, origin == "shared")
    draft = panel.get_by_role("button").filter(has_text="草稿 · 修订").filter(has_text=worker["label"])
    draft.click()
    button(panel, "试跑").click()
    trial = page.get_by_role("dialog", name="草稿试跑")
    button(trial, "真实试跑").click()
    trial.get_by_label("试跑输入").fill('{"date":"2026-12-01"}')
    with page.expect_response("**/trials/plan") as plan:
        button(trial, "核对本次权限").click()
    assert plan.value.status == 201, (origin, plan.value.status)
    cap = plan.value.json()["capability"]
    assert cap["protocol"] == "A2A" and cap["skill"] == "stock" and cap["fields"] == ["date"]
    for text in ("stock", "A2A 1.0", "HTTP+JSON", "允许技能"):
        expect(trial.locator(".capability-preview")).to_contain_text(text)
    trial.screenshot(path=OUT / f"{origin}-trial.png")
    button(trial, "关闭试跑").click()
    button(panel, "关闭智能体中心").click()
    record("worker-preview", origin=origin, protocol=cap["protocol"], fields=cap["fields"], skill=cap["skill"])


def editor(page, api, service, shared):
    origin, base, label = (("shared", "workspace/agent-definitions", "空间共享") if shared
                           else ("personal", "agents", "个人"))
    name = label + "盘点主管"
    prompt = "仅委派乙仓盘点，按日期核对库存。"
    options = request(api, base)["options"]
    worker, = [c for c in options["candidates"] if c.get("protocol") == "A2A"
               and c["ref"]["origin"] == origin and c["ref"]["version"] == 1]
    assert worker["tool_names"] == ["stock"]
    candidate = worker["ref"]
    description = f"A2A 外部专家 · {label} · 第 1 版"

    panel = center(page, shared)
    button(panel, "新建空间智能体" if shared else "新建智能体").click()
    button(panel, "主管").click()
    panel.get_by_label("名称", exact=True).fill(name)
    panel.get_by_label("提示词", exact=True).fill(prompt)
    button(panel, "资源与限制").click()
    panel.get_by_label("模型", exact=True).select_option(index=1)
    button(panel, "候选编排").click()
    panel.get_by_label("搜索候选").fill("A2A")
    entry = panel.get_by_role("list", name="可选专家").get_by_role("listitem").filter(has_text=description)
    expect(entry).to_contain_text(worker["label"])
    entry.get_by_role("button").click()
    chosen = panel.get_by_role("list", name="已选候选")
    expect(chosen).to_contain_text(description)
    button(panel, "移除候选 1").click()
    expect(chosen).to_have_count(0)
    entry.get_by_role("button").click()
    chosen.locator("summary").click()
    for text in ("允许技能或工具 · stock", "按仓库查询", "text/plain", "image/png"):
        expect(chosen).to_contain_text(text)
    assert service.token not in panel.inner_text()
    panel.screenshot(path=OUT / f"{origin}-selected.png")
    button(panel, "团队约束").click()
    button(panel, "添加步骤").click()
    step = panel.locator(".team article")
    step.get_by_label("步骤名称").fill("乙仓盘点")
    step.get_by_label("继承专家授权").uncheck()
    step.get_by_label("stock", exact=True).check()
    step.get_by_label("必需输入").fill("date")
    step.get_by_label("必需输出").fill("quantity")
    step.get_by_label("必需输出").blur()
    with page.expect_response(lambda r: r.url.endswith("/" + base) and r.request.method == "POST") as created:
        button(panel, "保存草稿").click()
    assert created.value.status == 201, (base, created.value.status)
    path = base + "/" + created.value.json()["id"]
    expect(panel.get_by_text("已保存草稿", exact=True)).to_be_visible()
    verify_step(request(api, path + "/draft")["content"], candidate, "乙仓盘点")

    page.reload()
    panel = center(page, shared)
    panel.get_by_role("button").filter(has_text=name).click()
    button(panel, "候选编排").click()
    expect(chosen).to_contain_text(description)
    button(panel, "团队约束").click()
    expect(step.get_by_label("stock", exact=True)).to_be_checked()
    expect(step.get_by_label("继承专家授权")).not_to_be_checked()
    expect(step.get_by_label("必需输入")).to_have_value("date")
    expect(step.get_by_label("必需输出")).to_have_value("quantity")
    step.get_by_label("步骤名称").fill("乙仓按日盘点")
    step.get_by_label("步骤名称").blur()
    expect(panel.get_by_text("已自动保存", exact=True)).to_be_visible()
    step.scroll_into_view_if_needed()
    panel.screenshot(path=OUT / f"{origin}-step.png")
    button(panel, "试跑").click()
    trial = page.get_by_role("dialog", name="草稿试跑")
    trial.get_by_label("试跑输入").fill("核对乙仓库存")
    with page.expect_response("**/trials/plan") as review:
        button(trial, "核对本次权限").click()
    assert review.value.status == 201, (review.value.status, review.value.text()[:150])
    expect(trial.locator(".capability-preview")).to_contain_text("A2A 1.0 HTTP+JSON")
    expect(button(trial, "开始真实试跑")).to_be_enabled()
    trial.screenshot(path=OUT / f"{origin}-supervisor-trial.png")
    button(trial, "关闭试跑").click()
    button(panel, "版本").click()
    button(panel, "无工具预览").click()
    expect(panel.locator(".preview pre")).to_contain_text(prompt)
    panel.get_by_label("版本名称").fill("固定乙仓查询")
    with page.expect_response(lambda r: r.url.endswith("/releases") and r.request.method == "POST") as published:
        button(panel, "发布版本").click()
    assert published.value.status == 200, (base, published.value.status)
    expect(panel.get_by_text("已发布版本", exact=True)).to_be_visible()
    item, = request(api, path + "/releases")["releases"]
    assert item["available"] and item["version"] == 1
    verify_step(item["content"], candidate, "乙仓按日盘点")
    assert service.token not in str(item)
    panel.screenshot(path=OUT / f"{origin}-published.png")
    button(panel, "关闭智能体中心").click()
    target, = [i for i in request(api, "chat/targets")["items"] if i["name"] == name]
    selection = dict(mode="supervisor", resource_id=target["resource_id"], version=target["version"])
    delegated, = request(api, "chat/preview", selection)["delegated"]
    assert delegated["candidate"] == candidate and delegated["protocol"] == "A2A"
    assert delegated["fields"] == ["date"] and delegated["skill"] == "stock"
    record("editor", origin=origin, supervisor=name, worker=candidate, version=item["version"],
           allowed=["stock"], fields=delegated["fields"], reopened=True, selected_again=True,
           edited=True, purpose=worker["purpose"], modes=worker["modalities"])
    worker_preview(page, worker, origin)


def main():
    OUT.mkdir(exist_ok=True, parents=True)
    with (
        peer() as service, model_probe() as model,
        patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32),
                   AET_MODEL_TARGETS=json.dumps([dict(id="local-vllm", label="回环", base=model.base)]),
                   AET_MCP_ENDPOINTS=service.card_url + "," + service.endpoint),
        environment() as (url, db, key),
        lab.client(url) as admin, sync_playwright() as play, play.chromium.launch() as browser,
    ):
        owner = credentials("owner")
        request(admin, "auth/setup", owner | {"setup_key": key}, 201)
        publish_model(admin, model, "space-models", "chat", False)
        model.book.clear()
        page = login(browser, url, owner)
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        with patch.object(connection_ui, "HERE", OUT):
            connection_ui.exercise(page, "智能体接入中心", service)
            connection_ui.exercise(page, "个人连接", service)
        for shared in (False, True):
            editor(page, admin, service, shared)
        assert all(path == "/card" and not auth for _, path, _, auth in service.calls)
        assert not model.book and not errors
        record("editor-PASS", chromium=browser.version, postgres=db.info.server_version,
               reads=len(service.calls), business=0, model_calls_after_setup=0, page_errors=errors)


if __name__ == "__main__":
    main()
