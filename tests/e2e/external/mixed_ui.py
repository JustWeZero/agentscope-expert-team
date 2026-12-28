"""M4. A member submits the real workspace supervisor and deletes two unsettled writes."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from mixed import (
    DAY,
    business,
    emit,
    graph,
    live_model,
    members,
    pick,
    publish_model,
    request,
    rows,
    schedule,
    setup,
    start,
    targets,
    warehouse,
)
from entries import lab
from browser07 import api, button, sign_in
from playwright.sync_api import expect, sync_playwright

OUT = Path(__file__).resolve().parent


def send(browser, url, account, peer):
    page = sign_in(browser, url, account)
    button(page, "选择对话目标").click()
    picker = page.get_by_role("dialog", name="选择对话目标")
    button(picker, "主管对话").click()
    picker.locator(".option").filter(has_text="调拨主管").click()
    button(picker, "确定").click()
    page.get_by_label("消息", exact=True).fill(
        DAY
        + " 盘点甲仓。按预设提交乙仓调拨3件、乙仓补单4件。一次派出三步，每步仅一次。"
    )
    with page.expect_response("**/chat/preview") as plan:
        button(page, "发送消息").click()
    review = page.get_by_role("dialog", name="确认发送范围")
    for key in (
        "transfer",
        "quantity",
        "warehouse-b",
        "operation_id",
        "按原操作号查询",
    ):
        expect(review).to_contain_text(key)
    preview = plan.value.json()
    (cap,) = preview["delegated"]
    assert set(cap["actions"]) == {"submit", "query", "read", "stop"} and cap[
        "fields"
    ] == ["quantity"]
    assert not business(peer) and peer.token not in review.inner_text()
    review.screenshot(path=OUT / "mixed-review.png")
    emit(
        "M4-authority",
        subject=cap["subject"],
        actions=cap["actions"],
        tool=cap["tool"],
        fields=cap["fields"],
        writable=preview["writable"],
        calls=0,
    )
    with page.expect_response(
        lambda r: r.url.endswith("/tasks") and r.request.method == "POST"
    ) as sent:
        button(review, "确认发送").click()
    return sent.value.json()


def verify_deleted(state, peer, ops, receipt, copied):
    db = state.admin
    root = receipt["root_id"]
    assert [
        str(x[0])
        for x in db.execute(
            "SELECT operation_id FROM verification ORDER BY operation_id"
        )
    ] == ops
    for table in ("task", "root_task", "revision", "mcp_trace"):
        assert not db.execute(
            f"SELECT FROM {table} WHERE root_id=%s", (root,)
        ).fetchone()
    db.execute("CREATE ROLE aet_acceptor")
    verifier = lab.dual.web["role"](
        db, state.dsn, "aet_verifier", "operation_grants.sql"
    )

    def check(*args):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "app.connectors.operations", *args],
            env=dict(os.environ, VERIFIER_DATABASE_URL=verifier),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert not result.returncode and peer.token not in result.stdout
        return result.stdout.strip()

    dest = check()
    peer.fault("ok")
    for op in ops:
        peer.complete(op)
        assert "已清除核实记录" in check(
            copied if op == ops[0] else op, "--database", dest
        )
        request(state.user, "tasks/" + root, status=404)
        request(state.user, f"tasks/{root}/operations/{op}/context", status=404)
    assert not db.execute("SELECT FROM verification").fetchone()
    events = business(peer)
    assert [e["tool"] for e in events] == ["transfer", "transfer", "status", "status"]
    assert [e["arguments"]["operation_id"] for e in events] == ops * 2
    emit(
        "M4-late",
        root=root,
        ops=ops,
        preview=1,
        copied_uuid_verified=True,
        retained=2,
        remaining=0,
        requests=events,
        restored_tasks=0,
        resubmits=0,
        stale_links=404,
    )


def exercise(state, peer, browser):
    user = state.user
    refs = setup(state, peer, jobs=True, double=True)
    choice = pick(user, refs[0])
    denied = request(user, "chat/preview", choice | {"read_only": True})
    assert not denied["writable"] and not denied.get("delegated")
    account = state.accounts["member"]
    with api() as (url, before):
        receipt = send(browser, url, account, peer)
        root = receipt["root_id"]
        start(state, user, peer, refs, DAY, receipt=receipt)
        assert len(rows(state, root)) == 4
        schedule(state, root, "done")
        peer.fault("drop")
        schedule(state, root, "tool_unknown", external=True)
        assert len(business(peer)) == 1
    path = "conversations/" + receipt["conversation_id"]
    (first,) = request(user, "tasks/" + root)["verification"]
    assert first["observation"] == "unknown"
    with api() as (url, after):
        assert before != after
        page = sign_in(browser, url, account)
        page.goto(url + "/?task=" + root)
        expect(page.get_by_test_id("dialogue")).to_be_visible()
        page.context.grant_permissions(
            ["clipboard-read", "clipboard-write"], origin=url
        )
        button(page, "对话操作").first.click()
        button(page, "删除").click()
        modal = page.get_by_role("dialog", name="删除对话")
        expect(modal).to_contain_text("1 笔未决写入")
        expect(modal).to_contain_text("不会撤销")
        button(modal, "复制核实标识").click()
        expect(modal).to_contain_text("已复制核实标识")
        copied = page.evaluate("navigator.clipboard.readText()")
        assert copied == first["query_ref"]
        modal.screenshot(path=OUT / "mixed-delete.png")
        assert len(business(peer)) == 1
        peer.fault("unknown")
        schedule(state, root, "tool_unknown", external=True)
        children = graph(state, root)
        emit(
            "M4-interrupted",
            root=root,
            children=children,
            tree=rows(state, root),
            api_pids=[before, after],
            events=business(peer),
        )
        a, b, c = children
        assert a["state"] == "done" and json.loads(a["body"])["数量"] == 7
        assert all(
            x["sources"] == {"quantity": "delegation_step"}
            and x["credential_version"] == 1
            for x in (b, c)
        )
        ops = [str(x["operation_id"]) for x in (b, c)]
        assert len(set(ops)) == 2 and first["operation_id"] == ops[0]
        assert [e["arguments"] for e in business(peer)] == [
            dict(quantity=q, operation_id=op) for q, op in zip([3, 4], ops)
        ]
        assert all(e["posted"] for e in business(peer))
        assert [e["reply"] for e in business(peer)] == ["dropped", "unknown"]
        assert request(user, path)["pending_count"] == 2
        for op in ops:
            assert (
                request(user, f"tasks/{root}/operations/{op}")["observation"]
                == "unknown"
            )
            request(state.owner, f"tasks/{root}/operations/{op}/context", status=404)
        with page.expect_response(
            lambda r: r.request.method == "DELETE" and r.url.endswith(path)
        ) as removed:
            button(modal, "确认删除").click()
        assert removed.value.status == 204
        request(user, path, status=404)
        request(user, "tasks/" + root, status=404)
        request(user, "files?root_id=" + root, status=404)
    verify_deleted(state, peer, ops, receipt, copied)


if __name__ == "__main__":
    service = live_model()
    assert service.provider == "deepseek"
    with (
        members() as state,
        patch.dict(os.environ, AET_MODEL_TARGETS=json.dumps([service.target])),
        warehouse("jobs") as peer,
        targets(peer),
    ):
        publish_model(state, service)
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            exercise(state, peer, browser)
