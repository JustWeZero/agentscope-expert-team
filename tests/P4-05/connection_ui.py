"""Run against an empty cluster and the built web client."""
import os
import secrets
import subprocess
import sys
from datetime import datetime, timezone
from uuid import uuid4
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "wire"), str(HERE.parent / "P4-10")]
from a2a_wire_peer import peer
from workspace import button, check, credentials, environment, expect, lab, login, record, sync_playwright


def exercise(page, title, service, out):
    button(page, title).click()
    panel = page.get_by_role("dialog", name=title)
    def click(label):
        button(panel, label).click()
        expect(button(panel, "关闭" + title)).to_be_enabled()
        if panel.get_by_role("alert").count():
            raise AssertionError(panel.get_by_role("alert").inner_text())

    click("A2A Agent")
    panel.get_by_label("Agent Card 地址").fill(service.card_url)
    click("读取卡片")
    expect(panel).to_contain_text(service.endpoint)
    panel.get_by_label("服务凭据", exact=True).fill(service.token)
    click("保存草稿")
    click("只读检测")
    panel.get_by_label("stock", exact=True).check()
    panel.get_by_label("允许外发的字段").fill("date")
    click("保存能力配置")
    click("只读检测")
    panel.get_by_label("版本名称").fill("乙仓盘点")
    click("发布连接")
    click("影响预览")
    expect(panel).to_contain_text("版本 1 · 乙仓盘点")
    expect(panel.get_by_label("服务凭据", exact=True)).to_have_value("")
    assert service.token not in panel.inner_text()
    assert all(path == "/card" and not auth for _, path, _, auth in service.calls)
    panel.locator(".content").evaluate("el => el.scrollTop = 0")
    page.screenshot(path=out / ("space.png" if title == "智能体接入中心" else "personal.png"))
    button(panel, "关闭" + title).click()


def review_version(page, api, member, out, *, shared):
    title = "智能体接入中心" if shared else "个人连接"
    base = "workspace/agent-connections" if shared else "agent-connections"
    item, = check(api.get(base), 200).json()["items"]
    path = f"{base}/{item['id']}"
    current = check(api.get(path + "/draft"), 200)
    if shared:
        forbidden = member.post(path + "/versions/1/disable", json={}, headers={
            "Idempotency-Key": uuid4().hex, "If-Match": current.headers["etag"],
        })
        check(forbidden, 403, "forbidden")

    origin = "shared" if shared else "personal"
    worker, = [item for item in check(member.get("chat/targets"), 200).json()["items"]
               if item["kind"] == "external" and item["origin"] == origin]
    target = dict(mode="mention", resource_id=worker["resource_id"], version=worker["version"])
    preview = check(member.post("chat/preview", json=target), 200).json()
    assert worker["version"] == 1 and preview["capability"]["fields"] == ["date"]

    button(page, title).click()
    panel = page.get_by_role("dialog", name=title)
    with page.expect_response("**/versions/1/impact") as impact:
        button(panel, "影响预览").click()
    counts = impact.value.json()
    assert impact.value.status == 200
    assert counts["shared"] == int(shared) and counts["personal"] == int(not shared)
    assert len(counts["definitions"]) == int(shared)
    expect(panel.locator(".impact")).to_contain_text("已有定义固定引用此版本")
    panel.locator(".impact").scroll_into_view_if_needed()
    page.screenshot(path=out / f"{origin}-impact.png")

    confirmations = []

    def confirm(dialog):
        confirmations.append(dialog.message)
        dialog.accept()

    page.once("dialog", confirm)
    with page.expect_response("**/versions/1/disable") as disabled:
        button(panel, "停用").click()
    assert disabled.value.status == 200
    assert len(confirmations) == 1 and "将阻止所有依赖该版本的新调用" in confirmations[0]
    expect(panel.get_by_role("status")).to_have_text("已停用此版本。")
    expect(button(panel, "停用")).to_have_count(0)
    if shared:
        page.screenshot(path=out / "shared-disabled.png")
    check(member.post("chat/preview", json=target), 409)
    check(member.post("tasks", json=dict(**target, command="submit", message='{"date":"2026-12-01"}',
                                         fingerprint=preview["fingerprint"]),
                      headers={"Idempotency-Key": uuid4().hex}), 409)
    button(panel, "关闭" + title).click()
    record("connection-version", origin=origin, impact=counts, confirmation=confirmations[0],
           disable=200, forbidden_member_disable=403 if shared else None,
           published_worker=worker["version"], disabled_preview=409, disabled_submit=409)


def main():
    out = HERE / ".runtime/connection"
    out.mkdir(parents=True, exist_ok=True)
    with (
        peer() as service,
        patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32),
                   AET_MCP_ENDPOINTS=service.card_url + "," + service.endpoint),
        environment() as (url, db, key),
        lab.client(url) as admin, lab.client(url) as member, sync_playwright() as play,
        play.chromium.launch() as browser,
    ):
        owner, person = [credentials(name) for name in ("owner", "member")]
        check(admin.post("auth/setup", json=owner | {"setup_key": key}), 201)
        check(member.post("auth/register", json=person), 201)
        owner_page = login(browser, url, owner)
        member_page = login(browser, url, person)
        expect(button(member_page, "智能体接入中心")).to_have_count(0)
        errors = []
        for page in (owner_page, member_page):
            page.on("pageerror", lambda error: errors.append(str(error)))
        exercise(owner_page, "智能体接入中心", service, out)
        exercise(member_page, "个人连接", service, out)
        for client, path, count in [(admin, "agents", 1), (admin, "workspace/agent-definitions", 1), (member, "agents", 2)]:
            options = check(client.get(path), 200).json()["options"]
            workers = [x for x in options["candidates"] if x.get("protocol") == "A2A" and x["ref"]["version"]]
            assert len(workers) == count, workers
            assert all(x["tool_names"] == ["stock"] for x in workers)
        before = len(service.calls)
        review_version(owner_page, admin, member, out, shared=True)
        review_version(member_page, member, member, out, shared=False)
        assert len(service.calls) == before and not errors
        assert all(method == "GET" and route == "/card" and not auth
                   for method, route, _, auth in service.calls)
        record("A2A-catalog", personal=1, shared=1, member=2, utc=datetime.now(timezone.utc).isoformat(),
               head=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
               python=sys.version.split()[0], chromium=browser.version, postgres=db.info.server_version,
               member_sees_shared_editor=False, card_reads=before, disable_and_denials_requests=0,
               business=0, page_errors=errors)


if __name__ == "__main__":
    main()
