"""Scenario E. Install in Chromium and run a real DeepSeek supervisor against the independent warehouse."""

import json
import logging
import os
import secrets
from time import perf_counter
from unittest.mock import patch

from mixed import (
    DAY, ROOT, business, emit, graph, live_model, members, pick, publish_model, request, schedule,
    targets, warehouse,
)
from live import publish
import map_ui
from query_ui import click, expect, lab, session, sync_playwright

OUT = ROOT / ".runtime/bearer"
BASE = "settings/capabilities"
NAME = "个人乙仓"
VARIABLES = "settings/variables"


def package(user):
    return next(item for item in request(user, BASE)["packages"] if item["name"] == NAME)


def source(user):
    choices = request(user, "agents")["options"]["connections"]
    return next(item["ref"] for item in choices if item["label"] == NAME + " · stock_agent")


def preview(page, dialog, peer, status=200, *, auth=True):
    start = perf_counter()
    offset = len(peer.events())
    with page.expect_response("**/settings/capabilities/preview/remote") as result:
        click(dialog, "预览")
    response = result.value
    assert response.status == status and peer.token not in response.text()
    events = peer.events()[offset:]
    if status == 200:
        expect(dialog.get_by_label("stock_agent", exact=True)).to_be_checked()
        assert [event["method"] for event in events] == ["initialize", "notifications/initialized", "tools/list"]
        assert all(event["subject"] == peer.subject for event in events)
    else:
        assert response.json()["error"]["code"] == "mcp_unavailable"
        assert len(events) == 1 and events[0]["method"] == "initialize" and events[0]["http_status"] == 401
    assert all(event["has_auth"] is auth for event in events)
    emit("E-preview", status=status, ms=round((perf_counter()-start)*1000, 1), events=events)


def first_install(state, page, peer):
    user = state.user
    group = page.locator("aside summary", has_text="个人偏好")
    if not group.evaluate("el => el.parentElement.open"):
        group.click()
    click(page, "个人能力包")
    panel = page.get_by_role("dialog", name="个人能力包")
    click(panel, "MCP 服务")
    panel.get_by_label("已登记的 MCP 地址").fill(peer.url)
    panel.get_by_label("包名称").fill(NAME)
    preview(page, panel, peer, 422, auth=False)
    panel.get_by_label("鉴权方式").select_option("bearer")
    field = panel.get_by_label("令牌", exact=True)
    assert field.get_attribute("type") == "password"
    panel.screenshot(path=OUT / "import.png")
    offset = len(peer.events())
    click(panel, "预览")
    assert field.evaluate("e => e.validity.valueMissing")
    for invalid in ({"bearer_token": ""}, {"bearer_token": "Bearer invalid"},
                    {"bearer_token": peer.token, "credential_variable": "OTHER"},
                    {"credential_variable": "MISSING"}, {"headers": {"Authorization": "unsupported"}}):
        response = user.post(BASE + "/preview/remote", json={"endpoint": peer.url, **invalid})
        assert response.status_code == 422 and peer.token not in response.text
    assert not peer.events()[offset:]
    before = request(user, VARIABLES)
    field.fill(secrets.token_hex(20))
    preview(page, panel, peer, 422)
    field.fill(peer.token)
    preview(page, panel, peer)
    assert before == request(user, VARIABLES)
    panel.get_by_label("stock_agent", exact=True).uncheck()
    panel.get_by_label("stock_agent", exact=True).check()
    panel.get_by_label("允许返回的字段").fill("quantity, ref")
    offset = len(peer.events())
    with page.expect_response("**/settings/capabilities/remote") as installed:
        click(panel, "安装能力包")
    assert installed.value.status == 201 and peer.token not in installed.value.text()
    item = panel.get_by_role("listitem").filter(has_text=NAME)
    click(item, "发布")
    expect(item).to_contain_text("版本 1")
    events = peer.events()[offset:]
    assert [e["method"] for e in events] == ["initialize", "notifications/initialized", "tools/list"] * 2
    assert all(e["subject"] == peer.subject and e["has_auth"] for e in events)
    assert not business(peer)
    owner = package(user)
    shared = package(state.owner)
    assert shared["credential_variable"] is None and shared["requires_credential"]
    assert owner["credential_variable"] and owner["credential_variable"] not in str(shared)
    path = BASE + "/preview/remote"
    count = len(peer.events())
    request(state.owner, path, dict(endpoint=peer.url, credential_variable=owner["credential_variable"]), 422)
    assert not peer.events()[count:]
    assert not any("stock_agent" in c["label"] for c in request(state.owner, "agents")["options"]["connections"])
    click(item, "刷新")
    assert field.input_value() == ""
    preview(page, panel, peer)
    click(panel, "保存刷新")
    expect(panel.get_by_role("status")).to_contain_text("没有变化")
    assert package(user)["active_version"] == 1
    click(panel, "关闭能力包")
    saved = request(user, VARIABLES)
    duplicate = installed.value.request.post_data_json
    request(user, BASE + "/remote", duplicate, 409)
    assert request(user, VARIABLES) == saved and not business(peer)
    assert peer.token not in str(page.context.storage_state(indexed_db=True))
    assert peer.token not in page.evaluate("JSON.stringify(sessionStorage)")
    emit("E-installed", package_id=owner["package_id"], version=1, events=events,
         business=0, cross_member=422, invalid_inputs_contacted=0, stored_plaintext=False, duplicate_rollback=True)
    return source(user)


def send(page, peer, *, supervisor):
    offset = len(peer.events())
    click(page, "选择对话目标")
    picker = page.get_by_role("dialog", name="选择对话目标")
    click(picker, "主管对话" if supervisor else "直接点名")
    picker.locator(".option").filter(has_text="库存主管" if supervisor else "库存单项").click()
    click(picker, "确定")
    message = "请核对乙仓 2026-12-01 的库存数量，列明来源。" if supervisor else json.dumps({"date": DAY})
    page.get_by_label("消息", exact=True).fill(message)
    with page.expect_response("**/chat/preview") as preview:
        click(page, "发送消息")
    review = page.get_by_role("dialog", name="确认发送范围")
    expect(review).to_contain_text("stock_agent")
    expect(review).to_contain_text(peer.subject)
    assert not peer.events()[offset:] and peer.token not in review.inner_text()
    if supervisor:
        review.screenshot(path=OUT / "delegation.png")
    with page.expect_response(lambda r: r.url.endswith("/tasks") and r.request.method == "POST") as sent:
        click(review, "确认发送")
    return preview.value.json(), sent.value.json()


def direct(state, page, peer):
    count = len(business(peer))
    _, receipt = send(page, peer, supervisor=False)
    root = receipt["root_id"]
    schedule(state, root, "done", external=True)
    expect(page.get_by_text("stock-B-2026-12-01", exact=False).first).to_be_visible()
    (event,) = business(peer)[count:]
    assert event["has_auth"] and event["subject"] == peer.subject and event["arguments"] == {"date": DAY}
    page.close()
    emit("E-direct", root=root, event=event)


def supervisor(state, browser, peer, service):
    user = state.user
    publish_model(state, service)
    (worker,) = [item for item in request(user, "chat/targets")["items"] if item["kind"] == "external"]
    ref = dict(origin="personal", id=worker["agent_id"], version=1)
    aid, _ = publish(
        state, kind="supervisor", name="库存主管", candidates=[ref],
        instructions="用户请求查询库存时派给乙仓，inputs 仅填 date 字段，格式 YYYY-MM-DD。有回执后直接答复数量及来源。",
        team=dict(steps=[dict(key="乙仓", candidate=ref, read_only=True, allowed_tools=["stock_agent"],
                              input_fields=["date"], output_fields=["quantity", "ref"])]),
    )
    target = pick(user, dict(origin="personal", id=aid, version=1))
    page = session(state, browser, user)
    plan, receipt = send(page, peer, supervisor=True)
    (cap,) = plan["delegated"]
    assert cap["subject"] == peer.subject and cap["fields"] == ["date"] and cap["candidate"] == ref
    assert cap["read_only"] and cap["actions"] == ["submit"] and peer.token not in str(plan)
    root = receipt["root_id"]
    offset = len(peer.events())
    schedule(state, root, "waiting")
    schedule(state, root, "done", external=True)
    schedule(state, root, "done")
    (child,) = graph(state, root)
    view = request(user, "tasks/" + root)
    (event,) = [e for e in peer.events()[offset:] if e["method"] == "tools/call"]
    assert event["subject"] == peer.subject and event["arguments"] == {"date": DAY}
    assert json.loads(child["body"]) == {"quantity": 12, "ref": event["ref"]}
    assert child["mcp_request_id"] and child["mcp_request_id"] == child["final_request_id"]
    assert "12" in view["answer"].replace(DAY, "") and view["state"] == "done" and not view["unmet_requirements"]
    assert [s["task_id"] for s in view["sources"]] == [str(child["task_id"])]
    assert peer.token not in str(view) and not state.model.book
    assert child["operation_id"] is None and not event["posted"]
    calls = state.admin.execute(
        """SELECT m.mode,m.outcome,m.generation_id IS NOT NULL AS received,m.task_id,m.provider_ms
           FROM model_call m JOIN task t USING(scope_id,task_id) WHERE t.root_id=%s ORDER BY m.started_at""", (root,),
    )
    models = [dict(zip([column.name for column in calls.description], row)) for row in calls]
    assert len(models) >= 2 and all(m["mode"] == "live" and m["received"] and m["outcome"] == "completed"
                                    and m["task_id"] != child["task_id"] for m in models)
    expect(page.get_by_test_id("answer")).to_have_text(view["answer"], timeout=25000)
    page.get_by_test_id("dialogue").screenshot(path=OUT / "delivery.png")
    page.close()
    emit("E-delivery", provider=service.provider, model=service.model, root=root, child=child, calls=models,
         events=peer.events()[offset:], answer=view["answer"], sources=view["sources"], final=view["final_result_ref"])
    return target


def lifecycle(state, page, peer, target):
    user = state.user
    count = len(business(peer))
    group = page.locator("aside summary", has_text="个人偏好")
    if not group.evaluate("el => el.parentElement.open"):
        group.click()
    click(page, "个人能力包")
    panel = page.get_by_role("dialog", name="个人能力包")
    item = panel.get_by_role("listitem").filter(has_text=NAME)
    click(item, "刷新")
    peer.rotate()
    preview(page, panel, peer, 422)
    field = panel.get_by_label("令牌", exact=True)
    field.fill(peer.token)
    preview(page, panel, peer)
    click(panel, "保存刷新")
    expect(item).to_contain_text("待发布")
    click(item, "发布")
    expect(item).to_contain_text("版本 2")
    request(user, "chat/preview", target, 409)
    pin = request(user, "mcp-tools/map", source(user))["ref"]
    name = package(user)["credential_variable"]
    variable = next(v for v in request(user, VARIABLES)["variables"] if v["name"] == name)
    params = dict(version=variable["version"], **variable["grants"][0])
    response = user.delete(VARIABLES + "/" + variable["variable_id"] + "/grant", params=params)
    assert response.status_code == 204
    assert pin not in [c["ref"] for c in request(user, "agents")["options"]["connections"]]
    offset = len(peer.events())
    request(user, BASE + "/preview/remote", dict(endpoint=peer.url, credential_variable=name), 422)
    assert not peer.events()[offset:]
    click(item, "刷新")
    panel.get_by_label("鉴权方式").select_option("none")
    expect(field).to_have_count(0)
    peer.anonymous()
    preview(page, panel, peer, auth=False)
    click(panel, "保存刷新")
    click(item, "发布")
    expect(item).to_contain_text("版本 3")
    assert package(user)["credential_variable"] is None
    assert all(not e["has_auth"] for e in peer.events()[offset:])
    current = source(user)
    click(item, "停用")
    expect(item).to_contain_text("已停用")
    request(user, "mcp-tools/map", current, 409)
    assert len(business(peer)) == count
    emit("E-lifecycle", rotated=2, old_preview=409, revoked=422, anonymous=3, disabled=409, new_calls=0)


if __name__ == "__main__":
    logging.disable(logging.INFO)
    OUT.mkdir(parents=True, exist_ok=True)
    map_ui.OUT = OUT
    service = live_model()
    assert service.provider == "deepseek"
    with members() as state, warehouse() as peer, targets(peer), patch.dict(
        os.environ, AET_MODEL_TARGETS=json.dumps([service.target]),
    ):
        lab.dual.slot(state.admin)
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = session(state, browser, state.user)
            emit("E-browser", chromium=browser.version)
            original = peer.token
            ref = first_install(state, page, peer)
            map_ui.review(state, page, peer, ref)
            page.close()
            target = supervisor(state, browser, peer, service)
            direct(state, session(state, browser, state.user), peer)
            lifecycle(state, session(state, browser, state.user), peer, target)
        for table, column in (("capability_package", "draft"), ("capability_release", "manifest"),
                              ("agent_draft_revision", "content"), ("mcp_package_pin", "report")):
            for (data,) in state.admin.execute(f"SELECT {column} FROM {table}"):
                assert original not in str(data) and peer.token not in str(data)
        emit("E-PASS")
