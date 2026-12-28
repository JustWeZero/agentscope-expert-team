"""Drive the built UI across two independent API processes using a real member."""

import logging
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from check import REV, business, emit, lab, members, publish, release, request, send, targets, warehouse
from browser07 import api, button, sign_in
from connections import spec, write

OUT = Path(__file__).resolve().parent


def detail(browser, url, account, root):
    page = sign_in(browser, url, account)
    page.goto(url + "/?task=" + root)
    expect(page.get_by_test_id("dialogue")).to_be_visible()
    with page.expect_response("**/operations/*/context") as response:
        button(page, "核实详情").click()
    assert response.value.status == 200
    modal = page.get_by_role("dialog", name="写入核实详情")
    expect(modal).to_contain_text("warehouse-b")
    expect(modal).to_contain_text("quantity")
    expect(button(modal, "刷新核实进度")).to_be_enabled()
    return page, modal


def browser_check(state, jobs, blind):
    lab.dual.slot(state.admin)
    user = state.user
    jobs_ref = publish(user, jobs, mode="jobs")
    _, target = release(user, jobs_ref)
    _, only_submit = release(user, publish(user, blind, "无查询", "submit"), "仅提交")
    base, op, original = send(state, jobs, target)
    other, _, single = send(state, blind, only_submit)
    request(user, other + "/verify", REV, 409)
    account = state.accounts["member"]
    with sync_playwright() as pw:
        with api() as (url, before), pw.chromium.launch() as browser:
            jobs.fault("unknown")
            page, modal = detail(browser, url, account, original["root_id"])
            expect(modal).to_contain_text("原服务未确认结果")
            expect(modal.get_by_label("核实标识", exact=True)).to_have_value(op)
            assert [e["tool"] for e in business(jobs)] == ["transfer", "status"]
            jobs.fault("ok")
            jobs.rotate()
            path = f"agent-connections/{jobs_ref['id']}"
            draft = request(user, path + "/draft")
            saved = write(user, path + "/draft", spec(jobs, mode="jobs"), draft=draft, method="PUT")
            assert write(user, path + "/detect", draft=saved)["verified"]
            button(modal, "刷新核实进度").click()
            expect(modal).to_contain_text("无法验证原身份")
            expect(modal).to_contain_text("凭据 v1")
            modal.screenshot(path=OUT / "rotation.png")
            button(modal, "停止跟踪").click()
            button(modal, "确认停止跟踪").click()
            expect(modal).to_contain_text("结果未知 · 已停止本地跟踪")
            assert request(user, base)["tracking"] == "stopped"
            request(user, base + "/verify", REV, 409)
        count = len(jobs.events())
        with api() as (url, after), pw.chromium.launch() as browser:
            assert before != after
            page, modal = detail(browser, url, account, original["root_id"])
            expect(modal).to_contain_text("结果未知 · 已停止本地跟踪")
            expect(button(modal, "停止跟踪")).to_have_count(0)
            page.set_viewport_size({"width": 390, "height": 844})
            assert modal.evaluate("el => el.scrollWidth <= el.clientWidth")
            modal.screenshot(path=OUT / "restart.png")
            page.context.close()
            _, modal = detail(browser, url, account, single["root_id"])
            expect(modal).to_contain_text("服务未提供原号查询")
            expect(modal).to_contain_text("未提供原号查询或可转交的核实标识")
            expect(modal.get_by_label("核实标识", exact=True)).to_have_count(0)
            modal.screenshot(path=OUT / "submit.png")
            assert len(jobs.events()) == count and len(business(blind)) == 1
            assert len(business(jobs)) == 2 and not state.model.book
            emit("X40-browser", version=browser.version, restarted=before != after,
                 stopped="unknown", after_restart_requests=0, new_writes=0,
                 jobs_events=business(jobs), submit_events=business(blind))


if __name__ == "__main__":
    logging.disable(logging.INFO)
    with members() as state, warehouse("jobs") as jobs, warehouse("submit") as blind, targets(jobs, blind):
        browser_check(state, jobs, blind)
