"""Verify real failed, retried and replaced turns through the production web app."""

import os
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
from playwright.sync_api import expect, sync_playwright
from pydantic import SecretStr

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path[:0] = [str(ROOT), str(HERE.parent / "server")]
import lifecycle as rig
from operations import (
    attach,
    button,
    cancelled,
    choose,
    credentials,
    environment,
    invoke,
    lab,
    picture,
    ready,
    response,
    sign_in,
    snapshot,
    submit,
)


def failure_view(page, url, root, retryable):
    page.goto(url + "/?task=" + root)
    api = url + "/api/v1/"
    failed = snapshot(page, api, root)
    blocked = failed["blocked"]
    assert blocked and failed["state"] == "failed"
    actions = failed["allowed_actions"]
    assert any(action["command"] == "retry" for action in actions) == retryable
    article = page.get_by_test_id("dialogue")
    expect(article).to_have_attribute("data-state", "failed")
    expect(article).to_contain_text(blocked["reason"])
    expect(article).to_contain_text(blocked["responsible"])
    expect(article).to_contain_text(f"剩余重试额度 {failed['retry_remaining']} 次")
    expect(button(page, "安全重试")).to_have_count(int(retryable))
    history = article.get_by_test_id("attempts").last
    history.locator("summary").click()
    expect(history.locator("li")).to_have_count(len(failed["attempts"]))
    return failed


def attempt_retry(page, url, root, emit, out):
    api = url + "/api/v1/"
    failed = failure_view(page, url, root, True)
    original = failed["task"]
    allowed = next(a for a in failed["allowed_actions"] if a["command"] == "retry")
    picture(page, out, "retryable")
    retry = invoke(page, "安全重试", "确认重试")
    with response(page, "POST", "/retry") as sent:
        retry.click()
    assert sent.value.status == 200, sent.value.text()
    assert (
        sent.value.json()["root_id"] == root
        and sent.value.request.post_data_json == allowed
    )
    ready(page, root)
    second = snapshot(page, api, root)
    assert (
        failed["revision_no"] == second["revision_no"]
        and failed["instance_id"] == second["instance_id"]
    )
    assert second["task"]["attempt_no"] == original["attempt_no"] + 1
    for key in ("task_id", "resource_id", "version"):
        assert second["task"][key] == original[key]
    assert len(second["attempts"]) == len(failed["attempts"]) + 1
    assert second["retry_remaining"] < failed["retry_remaining"]
    cancelled(page)
    page.reload()
    expect(page.get_by_test_id("dialogue")).to_have_attribute("data-state", "cancelled")
    expect(button(page, "安全重试")).to_have_count(0)
    assert snapshot(page, api, root)["retry_remaining"] == second["retry_remaining"]
    emit(
        "retry",
        root=root,
        version=original["version"],
        revision=failed["revision_no"],
        attempts=[original["attempt_no"], second["task"]["attempt_no"]],
        remaining=second["retry_remaining"],
        cancelled=True,
    )


def no_retry(page, url, root, emit, out, label):
    data = failure_view(page, url, root, False)
    expect(page.get_by_text("当前不可重试")).to_be_visible()
    picture(page, out, label)
    emit(
        "nonretryable",
        case_name=label,
        root=root,
        reason=data["blocked"]["code"],
        owner=data["blocked"]["responsible"],
        remaining=data["retry_remaining"],
    )
    return data


def reopen(page, url, root, emit, out, new_version):
    previous = no_retry(page, url, root, emit, out, "revoked")
    assert previous["blocked"]["code"] == "release_revoked"
    button(page, "另开目标").click()
    dialog = page.get_by_role("dialog", name="另开目标")
    use = button(dialog, "使用所选版本")
    expect(use).to_be_disabled()
    value = previous["task"]["resource_id"] + "/" + str(new_version)
    dialog.get_by_label("选择新目标").select_option(value)
    expect(use).to_be_enabled()
    picture(page, out, "replacement")
    use.click()
    expect(page.get_by_test_id("message")).to_have_value("")
    expect(page.get_by_label("待发送附件")).to_have_count(0)
    page.get_by_test_id("message").fill("改用新版本另开目标")
    with response(page, "POST", "/tasks") as submitted:
        page.get_by_test_id("send").click()
    assert submitted.value.status == 200, submitted.value.text()
    command = submitted.value.request.post_data_json
    assert (
        command["version"] == new_version
        and command["resource_id"] == previous["task"]["resource_id"]
    )
    assert not {"conversation_id", "attachments", "draft_id", "model"}.intersection(
        command
    )
    assert submitted.value.json()["conversation_id"] != previous["conversation_id"]
    fresh = submitted.value.json()["root_id"]
    ready(page, fresh)
    assert snapshot(page, url + "/api/v1/", root)["attempts"] == previous["attempts"]
    emit("reopened", old=root, new=fresh, new_version=new_version, carried_files=0)
    return fresh


def exercise(
    page, url, owner, db, gateway, store, server, first, second, thread, emit, out
):
    api = url + "/api/v1/"

    def run(root, outcome):
        thread.submit(rig.run, db, owner, gateway, store, root, outcome).result(
            timeout=70
        )

    def start(text, file=False):
        if page.get_by_test_id("dialogue").count():
            button(page, "新对话").click()
        page.get_by_label("选择预置专家").select_option(f"{first.resource_id}/1")
        choose(page, "新建实例")
        if file:
            attach(page, "旧材料.txt")
        data = submit(page, api, text, {"mode": "new"})
        assert data["task"]["version"] == 1
        return data["root_id"]

    def missing(file=False):
        root = start("暂时连接不可达", file)
        before = len(server.book)
        with patch.object(
            gateway, "_request", side_effect=httpx.ConnectTimeout("pre-send")
        ):
            run(root, "model_unavailable")
        assert len(server.book) == before
        return root

    attempt_retry(page, url, missing(), emit, out)
    assert len(server.book) == 0
    for text, outcome, label in (
        ("断流未知", "model_unknown", "unknown"),
        ("明确拒绝", "model_unavailable", "rejected"),
    ):
        root = start(text)
        before = len(server.book)
        run(root, outcome)
        data = no_retry(page, url, root, emit, out, label)
        assert data["blocked"]["code"] == outcome and len(server.book) == before + 1

    old = missing(True)
    before = len(server.book)
    owner.execute(
        "UPDATE resource_version SET revoked_at=clock_timestamp() WHERE (scope_id,resource_id,version)=(1,%s,%s)",
        (first.model_id, first.model_version),
    )
    fresh = reopen(page, url, old, emit, out, second.version)
    assert len(server.book) == before
    run(fresh, "done")
    expect(page.get_by_test_id("answer")).to_have_text("受控任务完成。")
    assert len(server.book) == before + 1 and server.book[-1]["model"] == "second-model"
    assert snapshot(page, api, old)["state"] == "failed"
    picture(page, out, "completed")
    emit(
        "completion",
        root=fresh,
        old_state="failed",
        models=[body["model"] for body in server.book],
    )


def run(tag):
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
        owner.execute("INSERT INTO queue_policy VALUES(1,1,true,20,2,'sandbox')")
        rig.LOCAL["register_slot"](owner)
        owner.execute("CREATE ROLE aet_scheduler")
        dsn = lab.role(owner, owner.info.dsn, "aet_runner", "scheduler_grants.sql")
        for grant in ("checkpoint", "model", "runner"):
            owner.execute((ROOT / f"db/{grant}_grants.sql").read_text("utf8"))
        route = rig.Connection(
            rig.SCOPE,
            uuid4(),
            "local-vllm",
            "first-model",
            "live",
            server.base + "/chat/completions",
            uuid4(),
            True,
            False,
        )
        alternate = replace(
            route, ref=uuid4(), model="second-model", credential_version=uuid4()
        )
        broker = rig.Broker(
            "live",
            [(source, SecretStr(server.secret)) for source in (route, alternate)],
            local_vllm_port=server.server_port,
        )
        first, second = (
            rig.publish(
                owner,
                rig.SCOPE,
                broker,
                source,
                name="固定版本专家",
                context_limit=8192,
            )
            for source in (route, alternate)
        )
        assert first.resource_id == second.resource_id and (
            first.version,
            second.version,
        ) == (1, 2)
        gateway = rig.Gateway(broker, timeout=30)
        store = rig.Store(rig.DB["client"](), os.environ["AET_FILES_BUCKET"])
        with (
            psycopg.connect(dsn, autocommit=True) as db,
            sync_playwright() as play,
            play.chromium.launch() as browser,
            ThreadPoolExecutor(1) as thread,
        ):
            emit("browser", chromium=browser.version, loopback=True)
            page = sign_in(browser, url, account)
            exercise(
                page,
                url,
                owner,
                db,
                gateway,
                store,
                server,
                first,
                second,
                thread,
                emit,
                out,
            )
            page.close()


if __name__ == "__main__":
    run(sys.argv[1])
