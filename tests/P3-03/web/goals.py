"""Independent goals and explicit one-way sources in the production browser."""

import json
import os
import runpy
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

import psycopg
from playwright.sync_api import expect, sync_playwright
from pydantic import SecretStr

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "tests/P2-06/web"))
from failures import button, credentials, environment, lab, response, rig, sign_in
from operations import attach, edition, invoke, snapshot, timings

lab.OUT = HERE / ".runtime"
waiting = runpy.run_path(str(ROOT / "tests/P1-23/server/fixtures.py"))["seed"]


def shot(page, out, name):
    assert page.evaluate("""() => [...document.querySelectorAll('dialog[open], .sources,.controls,.compose')]
        .every(el => el.scrollWidth <= el.clientWidth + 1)""")
    page.screenshot(path=out / (name + ".png"), animations="disabled")


def send(page, text):
    page.get_by_test_id("message").fill(text)
    with response(page, "POST", "/tasks") as posted:
        page.get_by_test_id("send").click()
        button(page, "确认发送").click()
    assert posted.value.status == 200, posted.value.text()
    expect(page.get_by_test_id("question").locator("p")).to_have_text(text)
    return posted.value.json()


def exercise(page, url, owner, run, server, emit, out):
    api = url + "/api/v1/"
    page.set_viewport_size({"width": 1280, "height": 880})
    first = send(page, "等待发票明细")
    root = first["root_id"]
    with response(page, "POST", "/guides") as applied:
        invoke(page, "补充本次要求", "提交引导", "金额用万元显示").click()
    assert applied.value.status == 200
    expect(page.get_by_test_id("dialogue")).to_contain_text("金额用万元显示")
    waiting(owner, root)
    expect(page.get_by_test_id("waiting")).to_be_visible(timeout=15000)
    expect(page.get_by_test_id("message")).to_be_editable()
    shot(page, out, "waiting")
    attach(page, "固定明细.txt")
    second = send(page, "核对第一个附件")
    assert (
        second["conversation_id"] == first["conversation_id"]
        and second["root_id"] != root
    )
    source = second["root_id"]
    assert (
        snapshot(page, api, root)["instance_id"]
        != snapshot(page, api, source)["instance_id"]
    )
    run(source)
    expect(page.get_by_test_id("answer")).to_have_text("受控任务完成。", timeout=15000)
    assert snapshot(page, api, root)["state"] == "waiting"
    page.set_viewport_size({"width": 390, "height": 810})
    button(page, "引用成果另开").click()
    panel = page.get_by_role("dialog", name="选择已有成果")
    item = panel.get_by_role("checkbox", name="最终答复")
    item.check()
    panel.get_by_role("checkbox", name="固定明细.txt").check()
    expect(panel).to_contain_text("1 份成果 · 1 份文件")
    shot(page, out, "selection")
    button(panel, "添加到新目标").click()
    expect(page.get_by_test_id("message")).to_be_focused()
    attach(page, "补充材料.txt")
    page.get_by_role("checkbox", name="本次只读").check()
    page.get_by_test_id("message").fill("合并前次成果和新材料")
    accepted = []

    def interrupted(route):
        result = route.fetch()
        assert result.status == 200, result.text()
        accepted.append(result.json())
        route.abort("failed")

    target = api + "tasks/" + source + "/reopen"
    page.route(target, interrupted)
    start = perf_counter()
    with page.expect_response("**/task-receipts?command=reopen") as replay:
        page.get_by_test_id("send").click()
        button(page, "确认发送").click()
    assert accepted == [replay.value.json()]
    elapsed = round((perf_counter() - start) * 1000)
    newest = accepted[0]["root_id"]
    assert owner.execute(
        "SELECT count(*) FROM read_only_goal WHERE root_id=%s", (int(newest),)
    ).fetchone()[0] == 1
    expect(page.get_by_test_id("question").locator("p")).to_have_text("合并前次成果和新材料")
    run(newest)
    expect(page.get_by_test_id("answer")).to_have_text("受控任务完成。", timeout=15000)
    assert len(server.book) == 2
    second_request = json.dumps(server.book[1], ensure_ascii=False)
    assert all(
        text in second_request
        for text in ["固定明细.txt", "补充材料.txt", "受控任务完成。"]
    )
    assert not any(
        text in second_request
        for text in ["等待发票明细", "金额用万元显示", "核对第一个附件"]
    )
    page.set_viewport_size({"width": 1280, "height": 830})
    button(page, "引用成果另开").click()
    expect(panel).to_contain_text("只读输入 2")
    shot(page, out, "provenance")
    button(panel, "关闭目标来源").click()
    button(page, "查看任务 #" + root).click()
    expect(page.get_by_test_id("waiting")).to_be_visible()
    with response(page, "POST", "/revise") as revised:
        invoke(page, "修改目标", "确认修改", "只处理已核实数据").click()
    assert revised.value.status == 200
    expect(page.get_by_test_id("question").locator("p")).to_have_text("只处理已核实数据")
    now = snapshot(page, api, root)
    assert (
        now["revision_no"] == 2
        and not now["questions"]
        and now["inputs"][0]["state"] == "discarded"
    )
    assert (
        snapshot(page, api, source)["state"]
        == snapshot(page, api, newest)["state"]
        == "done"
    )
    shot(page, out, "revision")
    emit(
        "goals",
        original=root,
        second=source,
        reopened=newest,
        other_waiting=True,
        source_model_calls=1,
        new_model_calls=1,
        receipt_recovered=True,
        reopen_recovery_ms=elapsed,
        new_inputs=2,
        old_question_closed=True,
        old_guide=now["inputs"][0]["state"],
        unrelated_redispatch=0,
    )


def main(tag, baseline=None):
    out = lab.OUT / tag
    out.mkdir(parents=True)
    with (
        environment(tag) as (url, owner, key, emit),
        lab.client(url) as client,
        rig.peer() as server,
        patch.object(rig.Handler, "reply", rig.respond),
    ):
        account = credentials("operator")
        assert (
            client.post("auth/setup", json=account | {"setup_key": key}).status_code
            == 201
        )
        owner.execute("INSERT INTO queue_policy VALUES(1,1,true,20,3,'sandbox')")
        rig.LOCAL["register_slot"](owner)
        owner.execute("CREATE ROLE aet_scheduler")
        dsn = lab.role(owner, owner.info.dsn, "aet_runner", "scheduler_grants.sql")
        for grant in ("checkpoint", "model", "runner"):
            owner.execute((ROOT / f"db/{grant}_grants.sql").read_text("utf8"))
        route = rig.Connection(
            rig.SCOPE,
            uuid4(),
            "local-vllm",
            "task-model",
            "live",
            server.base + "/chat/completions",
            uuid4(),
            True,
            False,
        )
        broker = rig.Broker(
            "live",
            [(route, SecretStr(server.secret))],
            local_vllm_port=server.server_port,
        )
        rig.publish(
            owner, rig.SCOPE, broker, route, name="简答专家", context_limit=8192
        )
        gateway = rig.Gateway(broker, timeout=30)
        store = rig.Store(rig.DB["client"](), os.environ["AET_FILES_BUCKET"])
        with (
            psycopg.connect(dsn, autocommit=True) as db,
            sync_playwright() as play,
            play.chromium.launch() as browser,
            ThreadPoolExecutor(1) as thread,
        ):

            def run(root):
                thread.submit(rig.run, db, owner, gateway, store, root, "done").result(
                    timeout=80
                )

            errors = []
            emit("browser", chromium=browser.version, loopback=True)
            page = sign_in(browser, url, account)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            if baseline:
                old = edition(browser, url, account, Path(baseline), emit, "3ed63e1")
                timings({"baseline": old, "candidate": page}, emit)
                old.close()
            exercise(page, url, owner, run, server, emit, out)
            assert not errors, errors
            page.close()


if __name__ == "__main__":
    main(*sys.argv[1:])
