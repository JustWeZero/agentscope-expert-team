"""X14-01: compare the user's approved scope with actual calls at an independent MCP warehouse."""

import logging
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter_ns

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "docs/verification/p4"))
from entries import business, emit, execute, lab, members, publish, release, request, targets, warehouse, write
from connections import write as manage
from query_ui import click, session

MESSAGE = '{"quantity":4}'
NAME = "共享仓库调拨"


def rejected(state, aid, target, peer):
    user = state.user
    proposal = dict(agent_id=aid, revision=2, mode="live", message=MESSAGE)
    request(user, "chat/preview", target | {"read_only": True}, 409)
    request(user, "trials/plan", proposal | {"read_only": True}, 409)
    plan = request(user, "trials/plan", proposal, 201)
    expired, = state.admin.execute(
        """INSERT INTO agent_trial_plan(scope_id,agent_id,draft_revision,mode,input_hash,approval_hash,expires_at)
           SELECT scope_id,agent_id,draft_revision,mode,input_hash,approval_hash,clock_timestamp()-interval '1 second'
           FROM agent_trial_plan WHERE plan_id=%s RETURNING plan_id""", (plan["plan_id"],)
    ).fetchone()
    error = write(user, "trials", {"plan_id": str(expired), "message": MESSAGE}, 409)
    assert error["error"]["code"] == "plan_expired"
    assert not business(peer)
    emit("X14-rejected", read_only_direct=409, read_only_trial=409, expired="plan_expired", business=0)


def trial(page, mode):
    click(page, "智能体中心")
    panel = page.locator("dialog.agent-center[open]").first
    panel.locator("li button").filter(has_text=NAME).filter(has_text="草稿").click()
    click(panel, "试跑")
    dialog = page.get_by_role("dialog", name="草稿试跑")
    title = "模拟试跑" if mode == "simulate" else "真实试跑"
    click(dialog, title)
    dialog.get_by_label("试跑输入").fill(MESSAGE)
    with page.expect_response("**/trials/plan") as response:
        click(dialog, "核对本次权限")
    scope = dialog.locator(".plan")
    expect(scope).to_contain_text(title)
    if mode == "simulate":
        expect(scope).to_contain_text("本次不会外发")
    return scope, response.value.json(), "开始" + title, "/trials"


def direct(page):
    click(page, "直接点名")
    picker = page.get_by_role("dialog", name="选择对话目标")
    picker.locator(".option").filter(has_text=NAME).click()
    click(picker, "确定")
    page.get_by_label("消息", exact=True).fill(MESSAGE)
    with page.expect_response("**/chat/preview") as response:
        click(page, "发送消息")
    scope = page.get_by_role("dialog", name="确认发送范围")
    expect(scope).to_contain_text("直接点名")
    expect(scope).to_contain_text("请勿重复提交")
    return scope, response.value.json(), "确认发送", "/tasks"


def execute_entry(state, browser, mode, peer, ref):
    before = len(business(peer))
    page = session(state, browser, state.user)
    scope, plan, submit, path = direct(page) if mode == "direct" else trial(page, mode)
    for text in ("warehouse-b", "允许执行 transfer", "quantity", "operation_id", "可按原操作号查询", "不发送文件"):
        expect(scope).to_contain_text(text)
    assert peer.token not in scope.inner_text() and peer.token not in str(plan)
    capability = plan["capability"]
    permissions = plan["permissions"]
    simulated = mode == "simulate"
    assert (capability["subject"], capability["tool"], capability["version"]) == (peer.subject, "transfer", ref["version"])
    assert capability["actions"] == ["submit", "query", "read", "stop"]
    assert plan["external_fields"] == ([] if simulated else ["quantity"])
    assert permissions["recipients"] == ([] if simulated else [peer.subject])
    assert permissions["writable_objects"] == ([] if simulated else ["transfer"])
    assert len(business(peer)) == before
    scope.screenshot(path=HERE / f"approval-{mode}.png")
    start = perf_counter_ns()
    with page.expect_response(lambda r: r.url.endswith(path) and r.request.method == "POST") as accepted:
        click(scope, submit)
    admitted = perf_counter_ns()
    assert accepted.value.ok and len(business(peer)) == before
    receipt = accepted.value.json()
    with ThreadPoolExecutor(1) as pool:
        pool.submit(execute, state, receipt).result()
    done = perf_counter_ns()
    root = receipt["root_id"]
    if mode == "direct":
        expect(page.get_by_text("单次运行已结束", exact=False)).to_be_visible()
    else:
        expect(page.locator(".trial-body")).to_contain_text("已完成")
    page.context.close()
    assert not state.admin.execute("SELECT 1 FROM question WHERE root_id=%s", (root,)).fetchone()
    trace = state.admin.execute(
        """SELECT h.operation_id::text,h.subject,h.sources,h.credential_version,o.observation
           FROM mcp_trace h JOIN operation o USING(scope_id,task_id,operation_id) WHERE h.root_id=%s""", (root,)
    ).fetchone()
    events = business(peer)[before:]
    if simulated:
        assert not events and not trace
    else:
        event, = events
        assert event["tool"] == "transfer" and event["posted"]
        assert event["arguments"] == {"quantity": 4, "operation_id": trace[0]}
        assert event["subject"] == peer.subject
        assert trace[1:] == (peer.subject, {"quantity": "message"}, 1, "accepted")
    emit("X14-entry", mode=mode, root=root, approved=plan["external_fields"], actions=capability["actions"],
         recipients=permissions["recipients"], writable=permissions["writable_objects"], pending_questions=0,
         before_submission_calls=0, trace=trace, events=events,
         submit_ms=round((admitted-start)/1e6, 3), execute_ms=round((done-admitted)/1e6, 3))


def run(state, browser, peer):
    lab.dual.slot(state.admin)
    user = state.user
    account = request(user, "auth/me")
    assert account["workspace_id"] == state.public and state.public not in account["managed_workspace_ids"]
    ref = publish(state.owner, peer, name="乙仓调拨接口", mode="jobs", shared=True)
    aid, target = release(user, ref, NAME)
    assert ref["origin"] == "shared"
    rejected(state, aid, target, peer)
    for mode in ("simulate", "live", "direct"):
        execute_entry(state, browser, mode, peer, ref)
    events = business(peer)
    assert len(events) == 2 and len({event["arguments"]["operation_id"] for event in events}) == 2
    preview = request(user, "chat/preview", target)
    plan = request(user, "trials/plan", dict(agent_id=aid, revision=2, mode="live", message=MESSAGE), 201)
    path = "workspace/agent-connections/" + ref["id"]
    manage(state.owner, path + "/versions/1/disable", draft=request(state.owner, path + "/draft"))
    count = len(peer.events())
    write(user, "tasks", target | dict(command="submit", message=MESSAGE, fingerprint=preview["fingerprint"]), 409)
    write(user, "trials", dict(plan_id=plan["plan_id"], message=MESSAGE), 409)
    assert len(peer.events()) == count and not state.model.book
    emit("X14-revoked", stale_direct=409, stale_trial=409, new_requests=0,
         member=True, chromium=browser.version, total_writes=2, model_calls=0)


if __name__ == "__main__":
    logging.disable(logging.INFO)
    with members() as state, warehouse("jobs") as peer, targets(peer), sync_playwright() as pw:
        with pw.chromium.launch() as browser:
            run(state, browser, peer)
