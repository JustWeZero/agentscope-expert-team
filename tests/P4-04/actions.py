"""G03: an accepted transfer offers one remote stop request and eventually one explicit result read."""

import logging
import runpy
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from check import REV, business, emit, execute, lab, members, publish, release, request, send, submit, targets, warehouse
from browser07 import api, button
from connections import write

OUT = Path(__file__).resolve().parent
detail = runpy.run_path(str(OUT / "browser.py"))["detail"]


def dropped_stop(state, peer, target):
    user = state.user
    _, receipt = submit(user, target, '{"quantity":5}')
    execute(state, receipt)
    root = receipt["root_id"]
    op = business(peer)[-1]["arguments"]["operation_id"]
    base = f"tasks/{root}/operations/{op}"
    peer.fault("drop")
    assert request(user, base + "/remote-stop", REV, 409)["error"]["code"] == "unconfirmed"
    peer.fault("ok")
    total = len(peer.events())
    request(user, base + "/remote-stop", REV, 409)
    assert len(peer.events()) == total
    assert request(user, base)["observation"] == "accepted"
    assert request(user, base + "/context")["stop_marked"]
    events = [e for e in business(peer) if e["arguments"]["operation_id"] == op]
    assert [e["tool"] for e in events] == ["transfer", "stop"]
    emit("G03-stop-lost", operation=op, repeat=409, observation="accepted", events=events)


def check(state, peer):
    user = state.user
    lab.dual.slot(state.admin)
    ref = publish(user, peer, mode="jobs")
    _, target = release(user, ref)
    base, op, receipt = send(state, peer, target)
    root = receipt["root_id"]
    total = len(peer.events())
    for action in ("read", "remote-stop"):
        request(user, base + "/" + action, REV, 409)
        request(state.owner, base + "/" + action, REV, 404)
        request(user, base + "/" + action, {"revision_no": 2}, 409)
        request(user, base + "/" + action, REV | {"operation_id": op}, 422)
    assert len(peer.events()) == total
    with sync_playwright() as pw, api() as (url, _), pw.chromium.launch() as browser:
        page, modal = detail(browser, url, state.accounts["member"], root)
        expect(modal).to_contain_text("已受理")
        expect(button(modal, "读取结果")).to_have_count(0)
        button(modal, "请求远端停止").click()
        modal.screenshot(path=OUT / "remote-confirm.png")
        button(modal, "确认请求远端停止").click()
        expect(modal).to_contain_text("停止请求已发出")
        expect(modal).to_contain_text("已受理")
        expect(button(modal, "请求远端停止")).to_have_count(0)
        modal.screenshot(path=OUT / "remote-requested.png")
        request(user, base + "/remote-stop", REV, 409)
        assert request(user, base)["observation"] == "accepted"
        assert [e["tool"] for e in business(peer)] == ["transfer", "status", "stop"]
        peer.complete(op)
        button(modal, "刷新核实进度").click()
        expect(modal).to_contain_text("已成功")
        expect(button(modal, "读取结果")).to_be_enabled()
        page.reload()
        button(page, "核实详情").click()
        button(modal, "读取结果").click()
        result = modal.get_by_role("region", name="原服务结果")
        expect(result).to_contain_text("transfer-" + business(peer)[0]["ref"])
        expect(result).to_contain_text('"quantity": 3')
        modal.screenshot(path=OUT / "remote-read.png")
        calls = business(peer)
        assert [e["tool"] for e in calls] == ["transfer", "status", "stop", "status", "read"]
        assert all(e["arguments"] == {"operation_id": op} for e in calls[1:])
        emit("G03-ui", version=browser.version, root=root, operation=op, events=calls, stop_replay=409)
        page.context.close()

    dropped_stop(state, peer, target)
    path = f"agent-connections/{ref['id']}"
    write(user, path + "/versions/1/disable", draft=request(user, path + "/draft"))
    count = len(peer.events())
    assert request(user, base + "/context")["actions"] == []
    request(user, base + "/read", REV, 409)
    assert len(peer.events()) == count and not state.model.book
    emit("G03-disabled", read=409, new_requests=0)


if __name__ == "__main__":
    logging.disable(logging.INFO)
    with members() as state, warehouse("jobs") as peer, targets(peer):
        check(state, peer)
