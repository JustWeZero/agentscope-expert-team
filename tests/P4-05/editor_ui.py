"""Compose native, MCP and A2A candidates in both Chromium supervisor editors."""

import json
import os
import secrets
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import connection_ui
from connection_ui import button, credentials, environment, expect, lab, login, peer, record, sync_playwright
from connections import publish as publish_mcp
from warehouse import warehouse

HERE = Path(__file__).resolve().parent
OUT = HERE / ".runtime/editor/mixed"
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


def seed_workers(api, mcp, shared):
    base = "workspace/agent-definitions" if shared else "agents"
    model, = request(api, base)["options"]["models"]
    mcp_connection = publish_mcp(api, mcp, name="丙仓库存", shared=shared)
    for body in (
        dict(kind="native", name="甲仓本地盘点", model=model["ref"]),
        dict(kind="external", name="丙仓 MCP 盘点", connection=mcp_connection),
    ):
        draft = request(api, base, body, 201, **{"Idempotency-Key": uuid4().hex})
        path = f'{base}/{draft["id"]}'
        etag = api.get(path + "/draft").raise_for_status().headers["etag"]
        request(api, path + "/releases", {"name": "首版"}, **{
            "If-Match": etag, "Idempotency-Key": uuid4().hex,
        })


def verify_steps(content, candidates, names, tools):
    assert content["candidates"] == candidates
    steps = content["team"]["steps"]
    assert len(steps) == len(candidates)
    for step, candidate, name, allowed in zip(steps, candidates, names, tools, strict=True):
        assert step["candidate"] == candidate and step["key"] == name
        assert step["allowed_tools"] == allowed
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
    prompt = "按日期核对甲、乙、丙三仓库存。"
    options = request(api, base)["options"]
    own = [c for c in options["candidates"] if c["ref"]["origin"] == origin and c["ref"]["version"] == 1]
    native, = [c for c in own if c["label"] == "甲仓本地盘点"]
    worker, = [c for c in own if c.get("protocol") == "A2A"]
    mcp, = [c for c in own if c["label"] == "丙仓 MCP 盘点"]
    assert worker["tool_names"] == ["stock"]
    assert mcp["tool_names"] == ["stock_agent"]
    candidates = [item["ref"] for item in (native, worker, mcp)]
    step_names = ["甲仓盘点", "乙仓盘点", "丙仓盘点"]
    tools = [[], ["stock"], ["stock_agent"]]

    panel = center(page, shared)
    button(panel, "新建空间智能体" if shared else "新建智能体").click()
    button(panel, "主管").click()
    panel.get_by_label("名称", exact=True).fill(name)
    panel.get_by_label("提示词", exact=True).fill(prompt)
    button(panel, "资源与限制").click()
    panel.get_by_label("模型", exact=True).select_option(index=1)
    button(panel, "候选编排").click()
    chosen = panel.get_by_role("list", name="已选候选")
    for index, (item, kind) in enumerate(zip(
        (native, worker, mcp), ("原生专家", "A2A 外部专家", "MCP 外部专家"), strict=True,
    ), 1):
        panel.get_by_label("搜索候选").fill(item["label"])
        entry = panel.get_by_role("list", name="可选专家").get_by_role("listitem").filter(
            has_text=f"{kind} · {label} · 第 1 版")
        add = button(entry, "加入候选 " + item["label"])
        add.click()
        expect(chosen.get_by_role("listitem")).to_have_count(index)
        button(panel, f"移除候选 {index}").click()
        expect(chosen.get_by_role("listitem")).to_have_count(index - 1)
        add.click()
    panel.get_by_label("搜索候选").clear()
    chosen.get_by_role("listitem").filter(has_text=worker["label"]).locator("summary").click()
    for text in ("允许技能或工具 · stock", "按仓库查询", "text/plain", "image/png"):
        expect(chosen).to_contain_text(text)
    assert service.token not in panel.inner_text()
    panel.screenshot(path=OUT / f"{origin}-selected.png")
    button(panel, "团队约束").click()
    steps = panel.locator(".team article")
    for index, (step_name, allowed) in enumerate(zip(step_names, tools, strict=True)):
        button(panel, "添加步骤").click()
        step = steps.nth(index)
        step.get_by_label("步骤名称").fill(step_name)
        step.get_by_label("继承专家授权").uncheck()
        for tool in allowed:
            step.get_by_label(tool, exact=True).check()
        step.get_by_label("必需输入").fill("date")
        step.get_by_label("必需输出").fill("quantity")
        step.get_by_label("必需输出").blur()
    with page.expect_response(lambda r: r.url.endswith("/" + base) and r.request.method == "POST") as created:
        button(panel, "保存草稿").click()
    assert created.value.status == 201, (base, created.value.status)
    path = base + "/" + created.value.json()["id"]
    expect(panel.get_by_text("已保存草稿", exact=True)).to_be_visible()
    verify_steps(request(api, path + "/draft")["content"], candidates, step_names, tools)

    page.reload()
    panel = center(page, shared)
    panel.get_by_role("button").filter(has_text=name).click()
    button(panel, "候选编排").click()
    expect(chosen.get_by_role("listitem")).to_have_count(3)
    for item in (native, worker, mcp):
        expect(chosen).to_contain_text(item["label"])
    button(panel, "团队约束").click()
    step = steps.nth(1)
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
    trial.get_by_label("试跑输入").fill("按 2026-12-01 核对三仓库存")
    with page.expect_response("**/trials/plan") as review:
        button(trial, "核对本次权限").click()
    assert review.value.status == 201, (review.value.status, review.value.text()[:150])
    scopes = trial.get_by_role("region", name="本次外发范围")
    expect(scopes).to_have_count(2)
    expect(scopes.filter(has_text="A2A 1.0 HTTP+JSON")).to_contain_text("stock")
    expect(scopes.filter(has_text="stock_agent")).to_contain_text("MCP")
    expect(button(trial, "开始真实试跑")).to_be_enabled()
    trial.screenshot(path=OUT / f"{origin}-supervisor-trial.png")
    button(trial, "关闭试跑").click()
    button(panel, "版本").click()
    button(panel, "无工具预览").click()
    expect(panel.locator(".preview pre")).to_contain_text(prompt)
    panel.get_by_label("版本名称").fill("固定三仓查询")
    with page.expect_response(lambda r: r.url.endswith("/releases") and r.request.method == "POST") as published:
        button(panel, "发布版本").click()
    assert published.value.status == 200, (base, published.value.status)
    expect(panel.get_by_text("已发布版本", exact=True)).to_be_visible()
    item, = request(api, path + "/releases")["releases"]
    assert item["available"] and item["version"] == 1
    step_names[1] = "乙仓按日盘点"
    verify_steps(item["content"], candidates, step_names, tools)
    assert service.token not in str(item)
    panel.screenshot(path=OUT / f"{origin}-published.png")
    button(panel, "关闭智能体中心").click()
    target, = [i for i in request(api, "chat/targets")["items"] if i["name"] == name]
    selection = dict(mode="supervisor", resource_id=target["resource_id"], version=target["version"])
    a2a, mcp_scope = request(api, "chat/preview", selection)["delegated"]
    assert a2a["candidate"] == worker["ref"] and a2a["protocol"] == "A2A"
    assert a2a["fields"] == ["date"] and a2a["skill"] == "stock"
    assert mcp_scope["candidate"] == mcp["ref"] and mcp_scope["tool"] == "stock_agent"
    assert mcp_scope["fields"] == ["date"]
    record("mixed-editor", origin=origin, supervisor=name, version=item["version"],
           candidates=[dict(kind=kind, **ref) for kind, ref in zip(
               ("native", "A2A", "MCP"), candidates, strict=True)],
           steps=[dict(name=name, allowed=allowed, required_inputs=["date"], required_outputs=["quantity"])
                  for name, allowed in zip(step_names, tools, strict=True)],
           preview=dict(a2a_skill=a2a["skill"], mcp_tool=mcp_scope["tool"], a2a_fields=a2a["fields"],
                        mcp_fields=mcp_scope["fields"]),
           reopened=True, all_selected_again=True, edited=True)
    worker_preview(page, worker, origin)


def main():
    OUT.mkdir(exist_ok=True, parents=True)
    record("configuration", head=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
           utc=datetime.now(UTC).isoformat(), python=sys.version.split()[0])
    with (
        peer() as service, warehouse() as mcp, model_probe() as model,
        patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32),
                   AET_MODEL_TARGETS=json.dumps([dict(id="local-vllm", label="回环", base=model.base)]),
                   AET_MCP_ENDPOINTS=",".join((service.card_url, service.endpoint, mcp.url))),
        environment() as (url, db, key),
        lab.client(url) as admin, lab.client(url) as member,
        sync_playwright() as play, play.chromium.launch() as browser,
    ):
        owner = credentials("owner")
        person = credentials("member")
        request(admin, "auth/setup", owner | {"setup_key": key}, 201)
        request(member, "auth/register", person, 201)
        publish_model(admin, model, "space-models", "chat", False)
        model.book.clear()
        errors = []
        for shared, api, account, entry in (
            (False, member, person, "个人连接"),
            (True, admin, owner, "智能体接入中心"),
        ):
            page = login(browser, url, account)
            page.on("pageerror", lambda err: errors.append(str(err)))
            connection_ui.exercise(page, entry, service, OUT)
            seed_workers(api, mcp, shared)
            editor(page, api, service, shared)
        assert all(path == "/card" and not auth for _, path, _, auth in service.calls)
        mcp_requests = [event["method"] for event in mcp.events()]
        assert "tools/list" in mcp_requests and "tools/call" not in mcp_requests
        assert not model.book and not errors
        record("mixed-editor-PASS", chromium=browser.version, postgres=db.info.server_version,
               a2a_card_reads=len(service.calls), a2a_business=0,
               mcp_methods=mcp_requests, mcp_business=0, model_calls_after_setup=0, page_errors=errors)


if __name__ == "__main__":
    main()
