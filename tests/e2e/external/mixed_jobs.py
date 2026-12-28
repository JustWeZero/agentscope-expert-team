"""Run one job-capable tool in each domain. Check the original handles and no implicit lifecycle calls."""

import json
import os
from time import perf_counter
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
    release,
    request,
    schedule,
    setup,
    start,
    submit,
    targets,
    trial,
    warehouse,
)
from connections import write as manage
from entries import write
from pathlib import Path
from browser07 import api, button, sign_in
from playwright.sync_api import expect, sync_playwright

REV = {"revision_no": 1}


def exercise(state, peer):
    user = state.user
    refs = setup(state, peer, jobs=True)
    target = pick(user, refs[0])
    aid, direct = release(user, refs[3], name="我的调拨")
    message = '{"quantity":3}'
    before = request(user, "chat/preview", target)
    (cap,) = before["delegated"]
    assert (
        cap["tool"] == "transfer"
        and cap["fields"] == ["quantity"]
        and cap["subject"] == peer.subject
    )
    assert set(cap["actions"]) == {"submit", "query", "read", "stop"}
    assert not business(peer)
    paths = []
    for index, mode in enumerate(("trial", "direct", "supervisor"), 1):
        begin = perf_counter()
        if mode == "supervisor":
            plan, receipt = submit(user, target, DAY + " 盘点甲仓，同时乙仓调拨3件。")
            assert plan == before
        else:
            plan, receipt = (
                trial(user, aid, message)
                if mode == "trial"
                else submit(user, direct, message)
            )
            assert all(cap[key] == value for key, value in plan["capability"].items())
        admission = round((perf_counter() - begin) * 1000, 3)
        root = receipt["root_id"]
        if mode == "supervisor":
            start(state, user, peer, refs, DAY, receipt=receipt)
            schedule(state, root, "done")
        assert len(business(peer)) == index - 1
        schedule(state, root, "done", external=True)
        assert len(business(peer)) == index
        event = business(peer)[-1]
        op = event["arguments"]["operation_id"]
        assert (
            event["arguments"] == dict(operation_id=op, quantity=3) and event["posted"]
        )
        assert event["subject"] == peer.subject and event["version"] == 1
        path = f"tasks/{root}/operations/{op}"
        if mode == "trial":
            request(user, path + "/context", status=404)
            path = f"trials/{receipt['id']}/" + path
            result = request(user, "trials/" + receipt["id"])["snapshot"]["answer"]
        elif mode == "direct":
            result = request(user, "tasks/" + root)["answer"]
        else:
            children = graph(state, root)
            result = children[1]["body"]
            emit("M4-jobs-graph", root=root, children=children)
        assert json.loads(result) == dict(
            operation_id=op, id=event["ref"], state="accepted"
        )
        trace = request(user, path + "/context")
        assert trace["actions"] == ["stop"] and trace["credential_version"] == 1
        assert trace["sources"] == {
            "quantity": "delegation_step" if mode == "supervisor" else "message"
        }
        assert (
            trace["connection_id"] == refs[3]["id"] and trace["connection_version"] == 1
        )
        request(state.owner, path + "/context", status=404)
        request(user, path + "/read", REV, 409)
        request(user, path + "/verify", dict(revision_no=2), 409)
        assert len(business(peer)) == index
        emit(
            "M4-job",
            entry=mode,
            root=root,
            admission_ms=admission,
            op=op,
            result=result,
            trace=trace,
            event=event,
        )
        paths.append((root, path, op))
    assert len(set(op for _, _, op in paths)) == 3
    root, path, op = paths[-1]
    request(
        user,
        path.replace("tasks/" + root, "tasks/" + paths[1][0]) + "/verify",
        REV,
        404,
    )
    request(
        user,
        path.replace("/operations/" + op, "/operations/" + paths[1][2]) + "/context",
        status=404,
    )
    assert len(business(peer)) == 3
    with api() as (url, _), sync_playwright() as pw, pw.chromium.launch() as browser:
        page = sign_in(browser, url, state.accounts["member"])
        page.goto(url + "/?task=" + root)
        with page.expect_response("**/operations/*/verify") as checked:
            button(page, "核实详情").click()
        assert checked.value.json()["observation"] == "accepted"
        modal = page.get_by_role("dialog", name="写入核实详情")
        expect(modal).to_contain_text("主管委派的步骤输入")
        expect(modal).to_contain_text("子任务 #" + str(children[1]["task_id"]))
        expect(button(modal, "请求远端停止")).to_be_enabled()
        expect(button(modal, "读取结果")).to_have_count(0)
        modal.screenshot(path=Path(__file__).with_name("mixed-accepted.png"))
        peer.complete(op)
        button(modal, "刷新核实进度").click()
        expect(button(modal, "读取结果")).to_be_enabled()
        expect(button(modal, "请求远端停止")).to_have_count(0)
        assert request(user, path + "/context")["actions"] == ["read"]
        with page.expect_response("**/operations/*/read") as read:
            button(modal, "读取结果").click()
        result = read.value.json()
        expect(modal).to_contain_text("transfer-" + business(peer)[2]["ref"])
        modal.screenshot(path=Path(__file__).with_name("mixed-read.png"))
    base = "workspace/agent-connections/" + refs[3]["id"]
    manage(
        state.owner,
        base + "/versions/1/disable",
        draft=request(state.owner, base + "/draft"),
    )
    request(user, path + "/read", REV, 409)
    request(user, "chat/preview", target, 409)
    write(
        user,
        "tasks",
        dict(
            **target,
            command="submit",
            message="旧主管",
            fingerprint=before["fingerprint"],
        ),
        409,
    )
    assert [e["tool"] for e in business(peer)] == ["transfer"] * 3 + [
        "status",
        "status",
        "read",
    ]
    assert all(e["arguments"] == {"operation_id": op} for e in business(peer)[3:])
    emit("M4-actions", stale=409, crossed_tree=404, events=business(peer), read=result)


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
        exercise(state, peer)
