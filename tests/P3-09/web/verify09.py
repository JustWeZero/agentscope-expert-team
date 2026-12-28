"""G02 browser checks on the production build, API and disposable operation ledger."""

import runpy
import sys
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tests/P3-07"))
from browser07 import api, button, sign_in
from scenario07 import emit, lab, members, release, request, submit

from app.operations import clear_deleted, unresolved
from app.storage import Scope, scoped

OUT = ROOT / ".runtime/P3-09/web"
PENDING = runpy.run_path(str(ROOT / "tests/P1-23/server/fixtures.py"))["pending"]


def add(state, root, queryable):
    db = state.admin
    scope = Scope(
        *db.execute(
            """SELECT scope_id,org_id,workspace_id,principal_id
        FROM membership JOIN root_task USING(scope_id) WHERE root_id=%s""",
            (int(root),),
        ).fetchone()
    )
    with scoped(db, scope):
        ref = PENDING(db, int(root), queryable=queryable)
    entry = request(state.user, f"tasks/{root}")["verification"][-1]
    assert entry["query_ref"] == ref
    return entry


def open_task(browser, url, state, root):
    page = sign_in(browser, url, state.accounts["member"])
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=url)
    page.goto(url + "/?task=" + root)
    expect(page.get_by_test_id("dialogue")).to_be_visible()
    return page


def preview(page, state, rid):
    page.get_by_label("选择预置专家").select_option(value=rid)
    page.get_by_test_id("message").fill("核对后记录本次结果")
    with page.expect_response("**/chat/preview") as scope:
        page.get_by_test_id("send").click()
    notice = scope.value.json()["verification_notice"]
    assert notice
    modal = page.get_by_role("dialog", name="确认发送范围")
    expect(modal.get_by_test_id("verification-notice")).to_have_text(notice)
    assert state.admin.execute("SELECT count(*) FROM root_task").fetchone() == (0,)
    modal.screenshot(path=OUT / "notice.png")
    button(modal, "返回编辑").click()
    expect(modal).to_have_count(0)
    emit("notice", before_submit=True, submitted=0)


def inspect(page, entry):
    expected = f"**/tasks/{entry['root_id']}/operations/{entry['operation_id']}"
    modal = page.get_by_role("dialog", name="写入核实详情")
    start = perf_counter()
    with page.expect_response(expected) as detail:
        button(page, "核实详情").click()
    assert detail.value.status == 200 and detail.value.request.method == "GET"
    assert detail.value.json() == entry
    expect(modal).to_contain_text(entry["notice"])
    expect(modal).to_contain_text(entry["responsible"])
    expect(modal).to_contain_text("请勿重复提交")
    expect(modal).to_contain_text("标记时间不能证明请求已发出")
    elapsed = round((perf_counter() - start) * 1000, 2)
    with page.expect_response(expected) as again:
        button(modal, "刷新核实进度").click()
    assert again.value.json() == entry and again.value.request.method == "GET"
    emit("detail", channel=entry["channel"], open_ms=elapsed, refresh="GET")
    return modal


def copy(page, modal, ref):
    button(modal, "复制核实标识").click()
    expect(modal).to_contain_text("已复制核实标识")
    assert page.evaluate("navigator.clipboard.readText()") == ref


def stop(page, entry, state):
    modal = inspect(page, entry)
    expect(modal).to_contain_text("服务未提供原号查询")
    expect(button(modal, "复制核实标识")).to_have_count(0)
    button(modal, "停止跟踪").click()
    expect(modal).to_contain_text("只结束本地等待")
    modal.screenshot(path=OUT / "confirm.png")
    button(modal, "返回").click()
    button(modal, "停止跟踪").click()
    with page.expect_response("**/operations/*/stop") as stopped:
        button(modal, "确认停止跟踪").click()
    assert stopped.value.request.post_data_json == {} and stopped.value.status == 200
    assert stopped.value.json() == entry | {"tracking": "stopped"}
    expect(modal).to_contain_text("结果未知 · 已停止本地跟踪")
    expect(button(modal, "停止跟踪")).to_have_count(0)
    modal.screenshot(path=OUT / "stopped.png")
    page.reload()
    expect(page.get_by_test_id("dialogue")).to_contain_text("已停止本地跟踪")
    assert request(state.user, "tasks/" + entry["root_id"])["verification"] == [
        entry | {"tracking": "stopped"}
    ]
    emit("stop_tracking", tracking="stopped", observation="unknown", restored=True)


def handoff(page, entry, state):
    root = entry["root_id"]
    path = "tasks/" + root
    chat = "conversations/" + request(state.user, path)["conversation_id"]
    ref = entry["query_ref"]
    modal = inspect(page, entry)
    expect(modal).to_contain_text("按原操作号查询")
    copy(page, modal, ref)
    modal.screenshot(
        path=OUT / "detail.png",
        mask_color="#dbe7e4",
        mask=[modal.get_by_label("核实标识", exact=True)],
    )
    field = modal.get_by_label("核实标识", exact=True)
    assert field.evaluate("el => el.scrollWidth <= el.clientWidth")
    page.set_viewport_size({"width": 390, "height": 844})
    assert modal.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert field.evaluate("el => el.scrollWidth <= el.clientWidth")
    modal.screenshot(
        path=OUT / "narrow.png",
        mask_color="#dbe7e4",
        mask=[modal.get_by_label("核实标识", exact=True)],
    )
    button(modal, "关闭核实详情").click()
    page.set_viewport_size({"width": 1280, "height": 1000})
    row = page.locator(".recent-row.current")
    button(row, "对话操作").click()
    button(page, "删除").click()
    delete = page.get_by_role("dialog", name="删除对话")
    expect(delete).to_contain_text("1 笔未决写入")
    expect(delete).to_contain_text("不会撤销远端操作")
    expect(delete).to_contain_text(entry["responsible"])
    copy(page, delete, ref)
    delete.screenshot(
        path=OUT / "delete.png",
        mask_color="#dbe7e4",
        mask=[delete.get_by_label("核实标识", exact=True)],
    )
    second = add(state, root, False)
    assert request(state.user, chat)["pending_count"] == 2
    with page.expect_response("**/" + chat) as gone:
        button(delete, "确认删除").click()
    assert gone.value.request.method == "DELETE" and gone.value.status == 204
    expect(page.get_by_test_id("dialogue")).to_have_count(0)
    for uri in (chat, path, path + "/operations/" + entry["operation_id"]):
        assert state.user.get(uri).status_code == 404
    db = state.admin
    retained = [unresolved(db, int(item["operation_id"])) for item in (entry, second)]
    assert all(retained)
    assert (
        str(retained[0].binding.query_ref) == ref
        and retained[1].binding.query_ref is None
    )
    for op in retained:
        assert clear_deleted(db, op, uuid4()) and not unresolved(db, op.operation_id)
    assert not state.model.book
    assert state.user.get(chat).status_code == 404
    emit(
        "delete_handoff",
        copied=True,
        preview=1,
        retained=2,
        cleared=2,
        old_links=404,
        model_calls=0,
    )


def exercise(state):
    lab.dual.slot(state.admin)
    _, rid = release(state, "核实演示", kind="native", tools=[{"name": "remember"}])
    target = {"mode": "mention", "resource_id": rid, "version": 1}
    with sync_playwright() as pw:
        with api() as (url, before), pw.chromium.launch() as browser:
            page = sign_in(browser, url, state.accounts["member"])
            preview(page, state, rid)
            one, _ = submit(state, target)
            first = add(state, one, False)
            two, _ = submit(state, target)
            second = add(state, two, True)
        with api() as (url, after), pw.chromium.launch() as browser:
            assert before != after
            page = open_task(browser, url, state, one)
            stop(page, first, state)
            page.context.close()
            page = open_task(browser, url, state, two)
            handoff(page, second, state)
            emit("browser", version=browser.version, new_api_process=True)


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True, parents=True)
    with members() as state:
        exercise(state)
    emit("summary", status="PASS")
