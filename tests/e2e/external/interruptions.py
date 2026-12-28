"""G02-01: three lost-outcome cases with a replacement API process and a real member browser."""

import json
import logging
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
PROOFS = ROOT / "docs/verification/p4"
sys.path[:0] = [str(PROOFS), str(ROOT / "tests/P3-07")]
from entries import RUN, business, emit, execute, lab, members, publish, release, request, submit, targets, warehouse
from browser07 import api, button, sign_in


def crash(state, root):
    holder = RUN.__globals__["register_slot"](state.admin)
    assert state.db.info.user == "aet_runner"
    spec = dict(dsn=state.db.info.dsn, password=state.db.pgconn.password.decode(), root=root, holder=str(holder))
    result = subprocess.run(
        [sys.executable, "-B", str(PROOFS / "kill.py"), "--worker"],
        input=json.dumps(spec).encode(), timeout=35, check=False,
    )
    assert result.returncode == 77
    deadline = monotonic() + 15
    while state.admin.execute("SELECT due>clock_timestamp() FROM task WHERE root_id=%s", (root,)).fetchone()[0]:
        assert monotonic() < deadline
        sleep(.1)
    ticket = RUN(state.db, state.admin, state.gateway, state.store, root, recovered=True, outcome="tool_unknown")
    assert ticket.offer.lease_epoch == "2"


def stage(state, user, peer, case):
    mode = "jobs" if case == "missing" else "submit"
    ref = publish(state.owner, peer, name=case, mode=mode, shared=True)
    _, target = release(user, ref, "仓库中断 " + case)
    preview, receipt = submit(user, target, '{"quantity":2}')
    notice = preview["verification_notice"]
    assert "请勿重复提交" in notice
    assert ("无法按原操作号核实" in notice) == (case != "missing")
    assert not business(peer)
    root = receipt["root_id"]
    if case == "lost":
        peer.fault("drop")
        execute(state, receipt, "tool_unknown")
        peer.fault("ok")
        posted, = business(peer)
        assert posted["posted"] and posted["reply"] == "dropped"
    else:
        crash(state, root)
        assert not business(peer)
    original, = request(user, "tasks/" + root)["verification"]
    assert original["observation"] == ("unknown" if case == "lost" else "sending")
    assert original["marked_at"] and bool(original["observed_at"]) == (case == "lost")
    assert original["queryable"] == (case == "missing")
    if case == "missing":
        peer.fault("http404")
    emit("G02-start", scenario=case, root=root, operation=original["operation_id"],
         notice=notice, marked=original["marked_at"], observed=original["observed_at"],
         worker_exit=None if case == "lost" else 77, new_lease_epoch=None if case == "lost" else 2)
    return original


def stop(page, url, user, peer, case, original):
    root, oid = original["root_id"], original["operation_id"]
    path = f"tasks/{root}/operations/{oid}"
    assert request(user, path) == original
    page.goto(url + "/?task=" + root)
    modal = page.get_by_role("dialog", name="写入核实详情")
    button(page, "核实详情").click()
    expect(button(modal, "刷新核实进度")).to_be_enabled()
    expect(modal).to_contain_text("结果未知")
    expect(modal).to_contain_text("请勿重复提交")
    expect(modal).to_contain_text(original["responsible"])
    if not original["observed_at"]:
        expect(modal).to_contain_text("是否发出未知")
        expect(modal).not_to_contain_text("最近记录")
    if case == "missing":
        expect(modal.get_by_label("核实标识", exact=True)).to_have_value(oid)
        button(modal, "复制核实标识").click()
        expect(modal).to_contain_text("已复制核实标识")
        assert page.evaluate("navigator.clipboard.readText()") == oid
        for _ in range(2):
            with page.expect_response("**/" + path + "/verify") as result:
                button(modal, "刷新核实进度").click()
            assert result.value.status == 409
            error = result.value.json()["error"]
            assert error["code"] == "unconfirmed", error
            expect(button(modal, "刷新核实进度")).to_be_enabled()
        expect(modal).to_contain_text("原服务未确认结果，已保留原记录")
        assert len(business(peer)) == 3
        assert all(
            event["tool"] == "status" and event["http_status"] == 404
            and event["arguments"] == {"operation_id": oid} for event in business(peer)
        )
    else:
        expect(modal).to_contain_text("服务未提供原号查询")
        expect(modal.get_by_label("核实标识", exact=True)).to_have_count(0)
        assert len(business(peer)) == int(case == "lost")
    assert request(user, path) == original
    modal.screenshot(path=HERE / f"{case}-before.png")
    button(modal, "停止跟踪").click()
    button(modal, "确认停止跟踪").click()
    expect(modal).to_contain_text("结果未知 · 已停止本地跟踪")
    page.reload()
    button(page, "核实详情").click()
    expect(button(modal, "刷新核实进度")).to_be_enabled()
    expect(modal).to_contain_text("结果未知 · 已停止本地跟踪")
    modal.screenshot(path=HERE / f"{case}-stopped.png")
    assert request(user, path) == original | {"tracking": "stopped"}
    request(user, path + "/verify", {"revision_no": 1}, 409)
    calls = business(peer)
    assert len(calls) == {"before-send": 0, "lost": 1, "missing": 3}[case]
    assert sum(event["posted"] for event in calls) == int(case == "lost")
    assert all(event["arguments"]["operation_id"] == oid for event in calls)
    emit("G02-stop", scenario=case, root=root, operation=oid, tracking="stopped",
         observation=original["observation"], responsible=original["responsible"],
         new_writes=0, calls=calls)


def run(state, peers):
    lab.dual.slot(state.admin)
    account = state.accounts["member"]
    with api() as (url, first), lab.dual.web["client"](url) as member:
        request(member, "auth/login", account)
        request(member, "auth/workspace", {"workspace_id": state.public})
        cases = [(peer, name, stage(state, member, peer, name)) for name, peer in peers.items()]
    with api() as (url, second), sync_playwright() as pw, pw.chromium.launch() as browser:
        assert first != second
        page = sign_in(browser, url, account)
        page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=url)
        for peer, name, original in cases:
            stop(page, url, state.user, peer, name, original)
        assert not state.model.book
        emit("G02-restart", first_pid=first, second_pid=second, chromium=browser.version, model_calls=0)


if __name__ == "__main__":
    logging.disable(logging.INFO)
    with (
        members() as state, warehouse("submit") as before, warehouse("submit") as lost,
        warehouse("jobs") as missing, targets(before, lost, missing),
    ):
        run(state, {"before-send": before, "lost": lost, "missing": missing})
