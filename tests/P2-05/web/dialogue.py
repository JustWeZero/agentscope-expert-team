"""X15. Send through the production browser and inspect real receipts in a disposable queue."""

import hashlib
import os
import runpy
import sys
from base64 import b64decode
from contextlib import contextmanager, nullcontext
from pathlib import Path
from statistics import median
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
from psycopg.conninfo import make_conninfo

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1] / "P1-19"), str(HERE.parents[1] / "P2-01/web")]
from verify import HEADERS, elapsed, measure, response, seed

from web import button, credentials, lab, prepare, sign_in

lab.OUT = HERE / ".runtime"


@contextmanager
def environment(name):
    storage = runpy.run_path(str(HERE.parents[1] / "P1-03/cluster.py"))
    with storage["cluster"]():
        dsn = make_conninfo(
            host="127.0.0.1",
            port=os.environ["TEST_PG"],
            dbname="postgres",
            user="postgres",
            password=os.environ["POSTGRES_PASSWORD"],
        )
        with (
            patch.dict(
                os.environ,
                TASK_ADMISSION_OPEN="1",
                AET_FILES_ENDPOINT=os.environ["TEST_URL"],
                AET_FILES_BUCKET=storage["BUCKET"],
                AET_FILES_ACCESS_KEY=os.environ["RUSTFS_ACCESS_KEY"],
                AET_FILES_SECRET_KEY=os.environ["RUSTFS_SECRET_KEY"],
            ),
            patch.object(lab.cluster, "cluster", lambda: nullcontext(dsn)),
            lab.environment(name) as server,
        ):
            yield server


def cancelled(page):
    with response(page, "POST", "/cancel") as sent:
        page.get_by_test_id("cancel").click()
    assert sent.value.status == 200
    expect(page.get_by_test_id("dialogue")).to_have_attribute("data-state", "cancelled")


def edition(browser, url, member, dist, emit, label):
    context = browser.new_context()
    files = [dist / "index.html", *(dist / "assets").iterdir()]
    routes = {
        url + ("/" if f.name == "index.html" else "/assets/" + f.name): f for f in files
    }
    for path in routes:
        context.route(path, lambda route: route.fulfill(path=routes[route.request.url]))
    emit(
        "web",
        label=label,
        assets={f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in files},
    )
    return sign_in(context, url, member)


def timings(pages, emit):
    samples = {label: [] for label in pages}
    previews = []

    def track(request):
        if request.url.endswith("/chat/preview"):
            previews.append(request.url)

    pages["candidate"].on("request", track)
    for trial in range(5):
        for label in pages if trial % 2 else reversed(pages):
            page = pages[label]
            text = "核对本期用量 " + str(trial)
            expect(
                page.get_by_label("选择预置专家").locator("option:checked")
            ).to_have_text("简答专家")
            page.get_by_test_id("message").fill(text)
            measure(page, "click", "[data-testid=send]", "[data-testid=question]")
            with response(page, "POST", "/tasks") as req:
                page.get_by_test_id("send").click()
            assert req.value.status == 200, (req.value.status, req.value.text())
            samples[label].append(elapsed(page))
            expect(page.get_by_test_id("question").locator("p")).to_have_text(text)
            cancelled(page)
            button(page, "新对话").click()
    pages["candidate"].remove_listener("request", track)
    assert not previews
    emit("first_message", preview_requests=len(previews))
    for label, values in samples.items():
        emit("send", label=label, samples_ms=values, median_ms=median(values))


def publish(page, api, name, kind="native", **content):
    options = page.request.get(api + "agents").json()["options"]
    model = next(
        item["ref"] for item in options["models"] if item["ref"]["origin"] == "preset"
    )
    result = page.request.post(
        api + "agents",
        headers=HEADERS | {"Idempotency-Key": uuid4().hex},
        data=dict(name=name, kind=kind, model=model, **content),
    )
    assert result.status == 201, result.text()
    path = api + "agents/" + result.json()["id"]
    tag = page.request.get(path + "/draft").headers["etag"]
    release = page.request.post(
        path + "/releases", headers=HEADERS | {"If-Match": tag}, data={"name": "首版"}
    )
    assert release.status == 200, release.text()
    return path


def picture(page, out, tag):
    assert page.evaluate("""() => [...document.querySelectorAll('.compose, .chat-dialog[open], .chat-dialog[open] .target-list, .toolbar')]
        .every(el => el.scrollWidth <= el.clientWidth + 1)""")
    page.screenshot(path=out / (tag + ".png"), animations="disabled")


def picker(page, mode):
    button(page, "选择对话目标").click()
    dialog = page.get_by_role("dialog", name="选择对话目标")
    button(dialog, mode).click()
    return dialog


def choose(dialog, name, confirm="确定"):
    dialog.get_by_role("button", name=name).click()
    button(dialog, confirm).click()
    expect(dialog).not_to_be_visible()


def attach(page, filename):
    with response(page, "POST", "/chat/attachments") as req:
        page.get_by_label("选择附件").set_input_files(
            {
                "name": filename,
                "mimeType": "text/plain",
                "buffer": "核对附件内容。".encode(),
            }
        )
    assert req.value.status in (200, 201), req.value.text()
    data = req.value.json()
    assert data["name"] == filename and data["version"] > 0
    expect(button(page, "移除 " + filename)).to_be_enabled()
    return data


def send(page, mode, text, *, confirm=False, conversation=None, cancel=True):
    page.get_by_test_id("message").fill(text)
    direct = mode == "chat" and not confirm and not conversation
    with (
        nullcontext() if direct else response(page, "POST", "/chat/preview") as preview,
        response(page, "POST", "/tasks") as sent,
    ):
        page.get_by_test_id("send").click()
        if confirm:
            button(page, "确认发送").click()
    assert sent.value.status == 200, sent.value.text()
    request = sent.value.request
    body = request.post_data_json
    assert body["mode"] == mode
    assert body["fingerprint"]
    if not direct:
        assert preview.value.status == 200, preview.value.text()
        assert body["fingerprint"] == preview.value.json()["fingerprint"]
    assert body.get("conversation_id") == conversation
    assert body["message"] == text and "model" not in body and "model_id" not in body
    assert request.headers["idempotency-key"]
    expect(page.get_by_test_id("question").locator("p")).to_have_text(text)
    receipt = sent.value.json()
    if conversation:
        assert receipt["conversation_id"] == conversation
    if cancel:
        cancelled(page)
    return receipt, request


def reject_changed(page, req, other, emit, db):
    before = db.execute("SELECT count(*) FROM root_task").fetchone()[0]
    body = req.post_data_json
    headers = HEADERS | {"Idempotency-Key": req.headers["idempotency-key"]}
    assert page.request.post(req.url, data=body, headers=headers).status == 200
    statuses = []
    for change in [{"attachments": body["attachments"][:1]}, {"resource_id": other}]:
        result = page.request.post(req.url, data=body | change, headers=headers)
        assert result.status == 409, (result.status, result.text())
        statuses.append(result.status)
    result = page.request.post(
        req.url,
        data=body | {"model": "other"},
        headers=HEADERS | {"Idempotency-Key": uuid4().hex},
    )
    assert result.status == 422, result.status
    assert db.execute("SELECT count(*) FROM root_task").fetchone()[0] == before
    emit(
        "rejections",
        replay=200,
        attachment=statuses[0],
        target=statuses[1],
        model=result.status,
        new_roots=0,
    )


def point_to_expert(page, api, emit, out, db):
    ordinary, first = send(page, "chat", "原对话只使用简答专家", cancel=False)
    button(page, "直接点名").click()
    dialog = page.get_by_role("dialog", name="选择对话目标")
    choose(dialog, "资料复核员", "另开对话")
    expect(page.get_by_test_id("dialogue")).to_have_count(0)
    expect(page.get_by_label("模型", exact=True)).to_have_count(0)
    first_file = attach(page, "资料一.txt")
    second_file = attach(page, "资料二.txt")
    assert first_file["draft_id"] == second_file["draft_id"]
    page.get_by_test_id("message").fill("逐份核对资料")
    page.get_by_test_id("send").click()
    modal = page.get_by_role("dialog", name="确认发送范围")
    expect(modal).to_contain_text("本人的专家记忆")
    expect(modal).to_contain_text("任务发起人")
    expect(modal).to_contain_text("资料二.txt")
    expect(page.get_by_test_id("send")).to_be_disabled()
    expect(page.get_by_test_id("message")).to_have_js_property("readOnly", True)
    picture(page, out, "review")
    button(modal, "返回编辑").click()
    expect(page.get_by_test_id("message")).to_have_value("逐份核对资料")
    mention, req = send(page, "mention", "逐份核对资料", confirm=True)
    body = req.post_data_json
    assert body["draft_id"] == first_file["draft_id"]
    assert body["attachments"] == [
        {k: f[k] for k in ("file_id", "version")} for f in (first_file, second_file)
    ]
    assert (
        ordinary["conversation_id"] != mention["conversation_id"]
        and ordinary["root_id"] != mention["root_id"]
    )
    assert first.post_data_json["resource_id"] != body["resource_id"]
    old = page.request.get(api + "conversations/" + ordinary["conversation_id"]).json()
    assert old["root_id"] == ordinary["root_id"] and old["mode"] == "chat"
    assert old["task"]["resource_id"] == first.post_data_json["resource_id"]
    assert not old["history"] and old["state"] == "active"
    cancel = next(
        action for action in old["allowed_actions"] if action["command"] == "cancel"
    )
    assert (
        page.request.post(
            api + "tasks/" + ordinary["root_id"] + "/cancel",
            data=cancel,
            headers=HEADERS | {"Idempotency-Key": uuid4().hex},
        ).status
        == 200
    )
    emit(
        "mention",
        ordinary=ordinary["root_id"],
        independent=mention["root_id"],
        original_unchanged=True,
        original_still_active=True,
        attachments=len(body["attachments"]),
        draft_reused=True,
        reviewed=True,
        disabled_during_review=True,
    )
    reject_changed(page, req, first.post_data_json["resource_id"], emit, db)
    followup, res = send(
        page,
        "mention",
        "追加核对",
        conversation=mention["conversation_id"],
        confirm=True,
    )
    assert (
        "attachments" not in res.post_data_json
        and followup["root_id"] != mention["root_id"]
    )
    emit(
        "followup", conversation=mention["conversation_id"], root_id=followup["root_id"]
    )


def switch_version(page, path, db, emit, out):
    tag = page.request.get(path + "/draft").headers["etag"]
    approved = page.request.post(
        path + "/releases", headers=HEADERS | {"If-Match": tag}, data={"name": "第二版"}
    )
    assert approved.status == 200, approved.text()
    with response(page, "GET", "/chat/targets") as available:
        page.reload()
    assert available.value.status == 200
    expect(page.locator(".toolbar .tag")).to_contain_text("第 1 版")
    first_file = attach(page, "原绑定.txt")
    dialog = picker(page, "直接点名")
    dialog.get_by_label("搜索对话目标").fill("资料复核员")
    dialog.locator(".option").filter(has_text="第 2 版").click()
    picture(page, out, "versions")
    button(dialog, "切换并移除附件").click()
    expect(page.get_by_label("待发送附件")).to_have_count(0)
    new_file = attach(page, "新版材料.txt")
    assert first_file["draft_id"] != new_file["draft_id"]
    receipt, request = send(page, "mention", "请用第二版核对", confirm=True)
    body = request.post_data_json
    assert (
        body["version"] == 2
        and body["draft_id"] == new_file["draft_id"]
        and "conversation_id" not in body
    )
    emit(
        "version",
        old=1,
        new=body["version"],
        distinct_drafts=True,
        new_root=receipt["root_id"],
    )
    page.get_by_test_id("message").fill("确认期间停用")
    page.get_by_test_id("send").click()
    expect(button(page, "确认发送")).to_be_visible()
    count = db.execute("SELECT count(*) FROM root_task").fetchone()[0]
    disabled = page.request.post(path + "/releases/2/disable", headers=HEADERS, data={})
    assert disabled.status == 200
    with response(page, "POST", "/tasks") as denied:
        button(page, "确认发送").click()
    assert denied.value.status == 409, denied.value.text()
    expect(page.get_by_role("alert")).to_contain_text("停用")
    expect(page.get_by_test_id("send")).to_be_disabled()
    expect(page.get_by_test_id("message")).to_have_value("确认期间停用")
    picture(page, out, "revoked")
    assert db.execute("SELECT count(*) FROM root_task").fetchone()[0] == count
    emit("withdrawn", status=409, job_count_delta=0, retained=True, send_disabled=True)


def switch_supervisor(page, api, emit, out):
    publish(page, api, "汇总主管", "supervisor", is_default=True)
    with response(page, "GET", "/chat/targets") as targets:
        page.reload()
    assert targets.value.status == 200
    dialog = picker(page, "主管对话")
    expect(dialog.get_by_role("button", name="汇总主管")).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(page.locator(".toolbar strong")).to_have_text("资料复核员")
    picture(page, out, "supervisors")
    button(dialog, "另开对话").click()
    first, req = send(page, "supervisor", "请汇总任务")
    first_file = attach(page, "第一份材料.txt")
    page.get_by_test_id("message").fill("改由另一位主管复核")
    dialog = picker(page, "主管对话")
    choose(dialog, "核对主管", "切换并移除附件")
    expect(page.get_by_test_id("message")).to_have_value("改由另一位主管复核")
    expect(page.get_by_label("待发送附件")).to_have_count(0)
    second_file = attach(page, "第二份材料.txt")
    assert second_file["draft_id"] != first_file["draft_id"]
    second, other = send(page, "supervisor", "改由另一位主管复核")
    body = other.post_data_json
    assert (
        first["conversation_id"] != second["conversation_id"]
        and first["root_id"] != second["root_id"]
    )
    assert body["resource_id"] != req.post_data_json["resource_id"]
    assert body["draft_id"] == second_file["draft_id"]
    assert body["attachments"] == [
        {"file_id": second_file["file_id"], "version": second_file["version"]}
    ]
    emit(
        "switch",
        conversations=[first["conversation_id"], second["conversation_id"]],
        distinct_drafts=True,
        carried_files=0,
    )


def verify(page, db, emit, url, out):
    api = url + "/api/v1/"
    publish(page, api, "核对主管", "supervisor")
    author = publish(
        page, api, "资料复核员", tools=[{"name": "remember"}, {"name": "ask_user"}]
    )
    with response(page, "GET", "/chat/targets") as targets:
        page.reload()
    assert targets.value.status == 200
    page.set_viewport_size({"width": 390, "height": 844})
    dialog = picker(page, "主管对话")
    expect(dialog).to_contain_text("尚无默认主管")
    expect(button(dialog, "确定")).to_be_disabled()
    picture(page, out, "no-default")
    button(dialog, "关闭选择").click()
    image = {
        "name": "资料.png",
        "mimeType": "image/png",
        "buffer": b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0T4AAAAASUVORK5CYII="
        ),
    }
    blocked = []
    page.on(
        "request",
        lambda r: (
            blocked.append(r.url)
            if r.url.endswith(("/chat/attachments", "/tasks"))
            else None
        ),
    )
    page.get_by_test_id("message").fill("核对这份材料")
    page.get_by_label("选择附件").set_input_files(image)
    expect(page.get_by_role("alert")).to_contain_text("当前目标不支持图片")
    expect(page.get_by_test_id("send")).to_be_disabled()
    page.get_by_test_id("message").press("Enter")
    expect(button(page, "移除 资料.png")).to_be_visible()
    picture(page, out, "image-blocked")
    assert not blocked
    emit("unsupported", uploads=0, submits=0, retained=True)
    button(page, "移除 资料.png").click()
    page.set_viewport_size({"width": 1366, "height": 850})
    point_to_expert(page, api, emit, out, db)
    switch_version(page, author, db, emit, out)
    switch_supervisor(page, api, emit, out)
    dialog = picker(page, "单次运行")
    choose(dialog, "简答专家", "另开对话")
    receipt, _ = send(page, "once", "只做一次")
    page.reload()
    expect(page.get_by_text("单次运行已结束，无法继续追问。")).to_be_visible()
    expect(page.get_by_test_id("message")).to_have_count(0)
    expect(page.locator(".toolbar strong")).to_have_text("简答专家")
    expect(button(page, "只做一次")).to_have_attribute("aria-current", "page")
    picture(page, out, "once")
    calls = db.execute("SELECT count(*) FROM model_call").fetchone()[0]
    assert calls == 0
    emit("once", root=receipt["root_id"], followup=False, model_calls=calls)


def run(name):
    out = lab.OUT / name
    out.mkdir(parents=True)
    with (
        environment(name) as (url, db, key, emit),
        lab.client(url) as owner,
        sync_playwright() as pw,
        pw.chromium.launch() as browser,
    ):
        member = credentials("member")
        prepare(db, owner, url, key, credentials("staff"), member)
        emit("browser", chromium=browser.version, synthetic_executor=True)
        page = sign_in(browser, url, member)
        pages = {"candidate": page}
        if len(sys.argv) > 2:
            pages["baseline"] = edition(
                browser, url, member, Path(sys.argv[2]), emit, "baseline"
            )
        timings(pages, emit)
        if "baseline" in pages:
            pages["baseline"].close()
        if not name.startswith("baseline"):
            seed(
                db,
                owner.get("auth/me").json(),
                page.request.get(url + "/api/v1/auth/me").json(),
            )
            verify(page, db, emit, url, out)
        page.close()


if __name__ == "__main__":
    run(sys.argv[1])
