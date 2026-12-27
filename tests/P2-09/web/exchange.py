"""X17. Cross two directed requests, promote a passive subscription, then revoke access."""

import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
from playwright.sync_api import expect, sync_playwright
from pydantic import SecretStr

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "tests/P2-06/web"))
from failures import (
    button,
    choose,
    credentials,
    environment,
    lab,
    response,
    rig,
    sign_in,
    submit,
)
from operations import HEADERS

lab.OUT = HERE / ".runtime"
NAME = "消息专家"
ANSWER = "受控任务完成。"


def row(dialog, item):
    return dialog.locator(f"li[data-message-id='{item['id']}']")


def shot(page, out, name):
    assert page.evaluate("""() => [...document.querySelectorAll('dialog[open], .message-center .agent-body')]
        .every(el => el.scrollWidth <= el.clientWidth + 1)""")
    page.screenshot(path=out / (name + ".png"), animations="disabled")


def opening(page):
    button(page, "任务消息").click()
    modal = page.get_by_role("dialog", name="任务消息", exact=True)
    expect(modal.get_by_role("heading", name="任务消息")).to_be_visible()
    settled(modal)
    return modal


def settled(dialog):
    expect(dialog.locator(".agent-body")).to_have_attribute(
        "aria-busy", "false", timeout=15000
    )
    expect(dialog.get_by_role("alert")).to_have_count(0)


def select(dialog, label, root):
    field = dialog.get_by_role("combobox", name=label)
    option = field.locator(f"option[value='{root}'], option[value^='{root}/']")
    expect(option).to_have_count(1)
    field.select_option(option.get_attribute("value"))
    settled(dialog)


def send(page, dialog, label):
    with response(page, "POST", "/messages") as result:
        button(dialog, label).click()
    reply = result.value
    assert reply.status in (200, 201), reply.text()
    settled(dialog)
    [item] = reply.json()["items"]
    expect(row(dialog, item)).to_contain_text(item["message"])
    return item, reply.request


def check_repeat(page, sent, item):
    headers = HEADERS | {"Idempotency-Key": sent.headers["idempotency-key"]}
    data = sent.post_data_json
    replay = page.request.post(sent.url, data=data, headers=headers)
    assert replay.status in (200, 201) and replay.json()["items"][0]["id"] == item["id"]
    conflict = page.request.post(
        sent.url, data={**data, "message": "旧键改写"}, headers=headers
    )
    assert conflict.status == 409, conflict.text()


def directed(page, dialog, api, roots, emit, out):
    a, b, c = roots
    messages = []
    accepted = []

    def interrupt(route):
        result = route.fetch()
        assert result.status in (200, 201), result.text()
        accepted.append(
            (result.json()["items"][0]["id"], route.request.headers["idempotency-key"])
        )
        route.abort("connectionreset")

    for to, text in [(b, "核对库存数量"), (c, "核对发票日期")]:
        button(dialog, "发送消息").click()
        select(dialog, "来源任务", a)
        select(dialog, "接收任务", to)
        dialog.get_by_role("textbox", name="消息内容").fill(text)
        label = "发送请求"
        if to == b:
            page.route(api + f"tasks/{a}/messages", interrupt, times=1)
            button(dialog, label).click()
            expect(dialog.get_by_role("alert")).to_contain_text("送达状态未确认")
            expect(dialog.get_by_role("textbox", name="消息内容")).to_have_value(text)
            label = "按原键重试"
        item, sent = send(page, dialog, label)
        assert (
            item["kind"] == "request"
            and item["source"] == sent.post_data_json["source"]
        )
        assert item["recipient"] == sent.post_data_json["recipient"]
        assert item["source"]["root_id"] == a and item["recipient"]["root_id"] == to
        if to == b:
            assert accepted == [(item["id"], sent.headers["idempotency-key"])]
        messages.append(item)
    answers = []
    for original, text in zip(
        reversed(messages), ("发票日期为六月九日", "库存有三十二件"), strict=True
    ):
        button(row(dialog, original), "回复请求").click()
        expect(
            dialog.get_by_role("heading", name="回复请求 #" + original["id"])
        ).to_be_visible()
        dialog.get_by_role("textbox", name="消息内容").fill(text)
        if not answers:
            page.set_viewport_size({"width": 390, "height": 844})
            shot(page, out, "reply")
            page.set_viewport_size({"width": 1280, "height": 820})
        item, sent = send(page, dialog, "发送回复")
        assert item["kind"] == "reply" and item["in_reply_to"] == original["id"]
        assert (
            item["source"] == original["recipient"]
            and item["recipient"] == original["source"]
        )
        check_repeat(page, sent, item)
        answers.append(item)
    expect(dialog.locator("li[data-message-id]")).to_have_count(4)
    select(dialog, "查看收发记录", b)
    expect(dialog.locator("li[data-message-id]")).to_have_count(2)
    expect(dialog).not_to_contain_text("发票日期")
    shot(page, out, "filtered")
    emit(
        "reverse",
        request_ids=[m["id"] for m in messages],
        answers_to=[m["in_reply_to"] for m in answers],
        sources=[m["source"] for m in answers],
        delivery_recovered=True,
        replay_duplicates=0,
    )
    return messages


def subscription(page, dialog, roots, emit, out):
    a, b, c = roots
    button(dialog, "订阅").click()
    settled(dialog)
    select(dialog, "来源任务", a)
    select(dialog, "接收任务", b)
    with response(page, "PUT", "/message-subscriptions") as saved:
        button(dialog, "保存订阅").click()
    assert saved.value.status in (200, 201), saved.value.text()
    settled(dialog)
    expect(button(dialog, "开启跟进")).to_be_visible()
    shot(page, out, "passive")
    button(dialog, "发送消息").click()
    dialog.get_by_role("combobox", name="发送方式").select_option("publish")
    dialog.get_by_role("textbox", name="消息内容").fill("先核对原始数据")
    published, sent = send(page, dialog, "发布消息")
    assert published["recipient"]["root_id"] == b and published["kind"] == "publish"
    check_repeat(page, sent, published)
    button(row(dialog, published), "标为已读").click()
    settled(dialog)
    expect(button(row(dialog, published), "标为已读")).to_have_count(0)
    emit("published", item=published["id"], recipient=b, read=True)
    button(dialog, "订阅").click()
    settled(dialog)
    select(dialog, "接收任务", c)
    button(dialog, "保存订阅").click()
    settled(dialog)
    button(dialog, "收件箱").click()
    settled(dialog)


def fetch_all(page, api):
    response = page.request.get(api + "task-messages")
    assert response.status == 200, response.text()
    return response.json()["items"]


def result_received(page, dialog, api, roots, emit, out):
    a, b, c = roots
    button(dialog, "刷新任务消息").click()
    settled(dialog)
    messages = fetch_all(page, api)
    notices = {m["recipient"]["root_id"]: m for m in messages if m["kind"] == "result"}
    assert set(notices) == {b, c}
    item = notices[b]
    assert item["recipient"]["root_id"] == b and item["source"]["root_id"] == a
    assert not item["message"] and not item["follow_up_id"] and not item["read_at"]
    expect(dialog).not_to_contain_text(ANSWER)
    button(row(dialog, item), "查看所引成果").click()
    details = page.get_by_role("dialog", name="成果与来源").filter(visible=True)
    expect(details).to_contain_text(ANSWER)
    ref = item["result_ref"]
    expect(details).to_contain_text("事件 #" + ref["ref"])
    expect(details).to_contain_text(f"第 {ref['version']} 版")
    shot(page, out, "reference")
    button(details, "关闭成果").click()
    expect(dialog).not_to_contain_text(ANSWER)
    button(row(dialog, notices[c]), "标为已读").click()
    settled(dialog)
    button(dialog, "订阅").click()
    settled(dialog)
    button(dialog.locator(f'[data-recipient="{c}"]'), "开启跟进").click()
    settled(dialog)
    with response(page, "PUT", "/message-subscriptions") as put:
        button(dialog.locator(f'[data-recipient="{b}"]'), "开启跟进").click()
    assert put.value.status == 200, put.value.text()
    settled(dialog)
    expect(button(dialog, "改为仅收取")).to_have_count(2)
    expect(dialog.get_by_role("combobox", name="投递方式")).to_have_value("follow")
    dialog.locator(f'[data-recipient="{c}"]').scroll_into_view_if_needed()
    shot(page, out, "following")
    request = put.value.request
    assert (
        page.request.put(
            request.url, data=request.post_data_json, headers=HEADERS
        ).status
        == 200
    )
    button(dialog, "收件箱").click()
    settled(dialog)
    result = next(m for m in fetch_all(page, api) if m["id"] == item["id"])
    follow = result["follow_up_id"]
    assert follow
    card = row(dialog, item)
    expect(card).to_contain_text("跟进 #" + follow)
    card.scroll_into_view_if_needed()
    shot(page, out, "notice")
    button(card, "标为已读").click()
    settled(dialog)
    checked = fetch_all(page, api)
    same = next(m for m in checked if m["id"] == item["id"])
    assert same["read_at"] and same["follow_up_id"] == follow
    read_first = next(m for m in checked if m["id"] == notices[c]["id"])
    assert read_first["read_at"] and read_first["follow_up_id"] is None
    assert all(
        not m["follow_up_id"]
        for m in checked
        if m["id"] != item["id"] and m["kind"] == "publish"
    )
    button(dialog, "订阅").click()
    settled(dialog)
    with response(page, "DELETE", "/message-subscriptions/" + b) as deleted:
        button(dialog.locator(f'[data-recipient="{b}"]'), "取消订阅").click()
    assert deleted.value.status == 204, deleted.value.text()
    settled(dialog)
    button(dialog, "取消订阅").click()
    settled(dialog)
    expect(dialog).to_contain_text("尚无订阅者")
    emit(
        "result",
        reference=ref,
        id=item["id"],
        follow=follow,
        follow_changes_after_repeat=0,
        after_read=0,
        already_read_before_follow=read_first["id"],
        already_read_wakes=0,
        unsubscribed=True,
    )
    return ref


def revoke(page, dialog, api, owner, expert, ref, emit, out):
    button(dialog, "收件箱").click()
    settled(dialog)
    expect(dialog).to_contain_text("核对发票日期")
    owner.execute(
        "UPDATE resource_version SET revoked_at=clock_timestamp() WHERE (scope_id,resource_id,version)=(1,%s,%s)",
        (expert.resource_id, expert.version),
    )
    button(dialog, "刷新任务消息").click()
    settled(dialog)
    expect(dialog).to_contain_text("暂无任务消息")
    expect(dialog).not_to_contain_text("核对发票日期")
    expect(dialog).not_to_contain_text(ANSWER)
    expect(button(dialog, "查看所引成果")).to_have_count(0)
    assert fetch_all(page, api) == []
    status = page.request.get(
        api + f"tasks/{ref['root_id']}/results/{ref['ref']}/{ref['version']}/content"
    ).status
    assert status == 404, status
    shot(page, out, "revoked")
    emit("revoked", messages=0, old_content=status)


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
        expert = rig.publish(
            owner, rig.SCOPE, broker, route, name=NAME, context_limit=8192
        )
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
            api = url + "/api/v1/"
            roots = []
            for text in ("汇总核对结果", "检查库存", "检查发票"):
                if roots:
                    button(page, "新对话").click()
                choose(page, "新建实例")
                roots.append(submit(page, api, text, {"mode": "new"})["root_id"])
            dialog = opening(page)
            expect(dialog).to_contain_text("暂无任务消息")
            directed(page, dialog, api, roots, emit, out)
            subscription(page, dialog, roots, emit, out)
            thread.submit(rig.run, db, owner, gateway, store, roots[0], "done").result(
                timeout=70
            )
            assert len(server.book) == 1
            ref = result_received(page, dialog, api, roots, emit, out)
            revoke(page, dialog, api, owner, expert, ref, emit, out)
            page.close()


if __name__ == "__main__":
    run(sys.argv[1])
