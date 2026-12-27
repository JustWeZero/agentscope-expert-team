"""X16. Exercise instance selection and in-flight operations on a disposable queue."""

import re
import sys
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "P2-05/web"))
from dialogue import (
    HEADERS,
    attach,
    button,
    cancelled,
    credentials,
    edition,
    environment,
    lab,
    picture,
    prepare,
    response,
    sign_in,
    timings,
)

lab.OUT = HERE / ".runtime"
GUIDE = "金额用万元展示"
FOLLOW = "做完再比较去年"


def snapshot(page, api, root):
    result = page.request.get(api + "tasks/" + str(root))
    assert result.status == 200, result.text()
    return result.json()


def ready(page, root):
    expect(page.get_by_test_id("dialogue")).to_have_attribute("data-state", "active")
    expect(
        page.get_by_test_id("dialogue").locator("details[data-testid=attempts]").last
    ).to_contain_text("实例 #")
    assert page.url.endswith("?task=" + root)


def choose(page, label):
    button(page, "选择实例").click()
    selector = page.get_by_role("dialog", name="选择实例")
    selector.get_by_role("button", name=re.compile("^" + label)).click()


def submit(page, api, message, instance, conversation=None):
    page.get_by_test_id("message").fill(message)
    with (
        response(page, "POST", "/chat/preview") as check,
        response(page, "POST", "/tasks") as submit,
    ):
        page.get_by_test_id("send").click()
    assert check.value.status == submit.value.status == 200, submit.value.text()
    posted = submit.value.request.post_data_json
    assert (
        posted["instance"] == check.value.request.post_data_json["instance"] == instance
    )
    assert posted.get("conversation_id") == conversation
    assert check.value.json()["fingerprint"] == posted["fingerprint"]
    root = submit.value.json()["root_id"]
    ready(page, root)
    current = snapshot(page, api, root)
    assert current["message"] == message and current["instance_id"]
    return current


def invoke(page, name, label, message=None):
    button(page, name).click()
    dialog = page.get_by_role("dialog", name=name)
    if message:
        dialog.get_by_role("textbox").fill(message)
    return button(dialog, label)


def lose_guide_response(page, api, root):
    path = "tasks/" + root + "/guides"
    accepts = []

    def interrupted(route):
        result = route.fetch()
        assert result.status == 200, result.text()
        accepts.append(result.json()["id"])
        route.abort("connectionreset")

    page.route(api + path, interrupted, times=1)
    action = invoke(page, "在途引导", "提交引导", GUIDE)
    with response(page, "GET", "/task-receipts?command=guide") as lookup:
        action.click()
    assert lookup.value.status == 200
    assert accepts == [lookup.value.json()["id"]]
    expect(page.get_by_label("任务补充记录").get_by_text(GUIDE)).to_be_visible()


def submit_followup(page, api, root):
    action = invoke(page, "做完再问", "排队追问", FOLLOW)
    with response(page, "POST", "/follow-ups") as answer:
        action.click()
    assert answer.value.status == 200, answer.value.text()
    expect(button(page, "做完再问")).to_have_count(0)
    req = answer.value.request
    replay = page.request.post(
        req.url,
        data=req.post_data_json,
        headers=HEADERS | {"Idempotency-Key": req.headers["idempotency-key"]},
    )
    assert replay.status == 200 and replay.json()["id"] == answer.value.json()["id"]
    current = snapshot(page, api, root)
    assert [
        (item["kind"], item["message"], item["state"]) for item in current["inputs"]
    ] == [("guide", GUIDE, "queued"), ("follow_up", FOLLOW, "queued")]
    return current


def held_input(page, db, api, subjects, emit, out):
    first, second = subjects
    root = second["root_id"]
    lose_guide_response(page, api, root)
    current = submit_followup(page, api, root)
    page.reload()
    ready(page, root)
    expect(page.get_by_label("任务补充记录").locator("li")).to_have_count(2)
    expect(page.get_by_label("任务补充记录")).to_contain_text("等待下次推理")
    expect(page.get_by_label("任务补充记录")).to_contain_text("等待原任务完成")
    expect(page.get_by_test_id("attempts")).to_contain_text(
        "实例 #" + second["instance_id"]
    )
    picture(page, out, "queued")
    assert snapshot(page, api, first["root_id"])["inputs"] == []
    assert db.execute(
        "SELECT count(*) FROM root_task WHERE root_id>%s", (root,)
    ).fetchone() == (0,)
    emit(
        "queued",
        root=root,
        guide_receipt_recovered=True,
        followup_receipts=2,
        inputs=len(current["inputs"]),
        new_roots=0,
    )
    return current


def revise(page, stale, api, current, emit, out):
    root = current["root_id"]
    stale.goto(page.url)
    ready(stale, root)
    original = invoke(stale, "修改目标", "确认修改", "这份文字只在第二页输入")
    expect(original).to_be_enabled()
    message = "改为核对税前金额"
    action = invoke(page, "修改目标", "确认修改", message)
    with response(page, "POST", "/revise") as changed:
        action.click()
    assert changed.value.status == 200, changed.value.text()
    assert changed.value.json()["root_id"] == root
    expect(page.get_by_test_id("question")).to_have_text(message)
    expect(original).to_be_disabled()
    dialog = stale.get_by_role("dialog", name="修改目标")
    expect(dialog.get_by_role("alert")).to_contain_text("操作已失效")
    expect(dialog.get_by_role("textbox")).to_have_value("这份文字只在第二页输入")
    picture(stale, out, "stale")
    button(dialog, "返回").click()
    updated = snapshot(page, api, root)
    assert updated["revision_no"] == current["revision_no"] + 1
    assert updated["instance_id"] == current["instance_id"]
    assert all(item["state"] == "discarded" for item in updated["inputs"])
    sent = changed.value.request
    late = page.request.post(
        sent.url,
        data=sent.post_data_json,
        headers=HEADERS | {"Idempotency-Key": uuid4().hex},
    )
    assert late.status == 409, late.text()
    emit(
        "revision",
        root=root,
        revision=updated["revision_no"],
        old_action=late.status,
        stale_disabled=True,
        discarded=len(updated["inputs"]),
    )
    return updated


def reuse(page, api, first, current, emit, out):
    cancelled(page)
    cid = current["conversation_id"]
    with page.expect_response(lambda r: "/instances?" in r.url) as listing:
        button(page, "选择实例").click()
    assert listing.value.status == 200, listing.value.text()
    available = listing.value.json()["items"]
    iid = current["instance_id"]
    assert any(i["compatible"] and i["id"] == iid for i in available)
    assert all(
        i["conversation_id"] == cid and i["id"] != first["instance_id"]
        for i in available
    )
    dialog = page.get_by_role("dialog", name="选择实例")
    option = dialog.get_by_role("button", name="实例 #" + iid)
    expect(option).to_be_enabled()
    picture(page, out, "reuse")
    option.click()
    reused = submit(
        page, api, "复用这一实例核对下一批", {"mode": "reuse", "id": iid}, cid
    )
    assert reused["instance_id"] == iid and reused["root_id"] != current["root_id"]
    cancelled(page)
    choose(page, "自动匹配")
    auto = submit(page, api, "自动匹配后再核对一次", {"mode": "auto"}, cid)
    assert auto["instance_id"] == iid
    cancelled(page)
    emit(
        "instances",
        conversation=cid,
        explicit=iid,
        automatic=auto["instance_id"],
        isolated=first["instance_id"],
        new_roots=[reused["root_id"], auto["root_id"]],
    )


def same_thread(page, api, db, emit, out):
    button(page, "新对话").click()
    choose(page, "新建实例")
    left = attach(page, "报价甲.txt")
    first = submit(page, api, "分析报价甲", {"mode": "new"})
    cid = first["conversation_id"]
    root = first["root_id"]
    button(page, "选择实例").click()
    dialog = page.get_by_role("dialog", name="选择实例")
    busy = dialog.get_by_role("button", name="实例 #" + first["instance_id"])
    expect(busy).to_be_disabled()
    expect(busy).to_contain_text("任务进行中")
    picture(page, out, "busy")
    dialog.get_by_role("button", name=re.compile("^新建实例")).click()
    expect(button(page, "退出并行提问")).to_be_enabled()
    right = attach(page, "报价乙.txt")
    second = submit(page, api, "分析报价乙", {"mode": "new"}, cid)
    assert (
        second["conversation_id"] == cid
        and first["instance_id"] != second["instance_id"]
    )
    assert second["task"]["resource_id"] == first["task"]["resource_id"]
    for subject, attachment in ((first, left), (second, right)):
        row = db.execute(
            """SELECT root_id,name FROM input_draft JOIN input_file USING(scope_id,draft_id)
            WHERE draft_id=%s AND ordinal=1""",
            (attachment["draft_id"],),
        ).fetchone()
        assert row == (int(subject["root_id"]), attachment["name"])
        assert snapshot(page, api, subject["root_id"])["state"] == "active"
    button(page, "查看任务 #" + root).click()
    expect(page.get_by_test_id("question")).to_have_text(first["message"])
    page.reload()
    expect(page.get_by_test_id("question")).to_have_text(first["message"])
    expect(button(page, "查看最新任务")).to_be_enabled()
    expect(page.locator(".conversation-title strong")).to_have_text("简答专家")
    picture(page, out, "earlier")
    cancelled(page)
    assert snapshot(page, api, second["root_id"])["state"] == "active"
    button(page, "查看最新任务").click()
    expect(page.get_by_test_id("question")).to_have_text(second["message"])
    ready(page, second["root_id"])
    cancelled(page)
    emit(
        "same_thread",
        conversation=cid,
        roots=[root, second["root_id"]],
        instances=[first["instance_id"], second["instance_id"]],
        files=[left["file_id"], right["file_id"]],
        busy_disabled=True,
        pinned_refresh=True,
        cancelled_independently=True,
    )


def verify(page, stale, api, db, emit, out):
    subjects = []
    files = []
    for label in ("甲仓", "乙仓"):
        choose(page, "新建实例")
        attached = attach(page, label + ".txt")
        files.append(attached["draft_id"])
        subjects.append(submit(page, api, "核对" + label + "金额", {"mode": "new"}))
        if label == "甲仓":
            button(page, "新对话").click()

    first, second = subjects
    assert (
        first["instance_id"] != second["instance_id"]
        and first["conversation_id"] != second["conversation_id"]
    )
    assert first["task"]["resource_id"] == second["task"]["resource_id"]
    for order, subject in enumerate(subjects):
        row = db.execute(
            """SELECT root_id,name FROM input_draft JOIN input_file USING(scope_id,draft_id)
            WHERE draft_id=%s AND ordinal=1""",
            (files[order],),
        ).fetchone()
        assert row == (int(subject["root_id"]), ("甲仓.txt", "乙仓.txt")[order])
        assert snapshot(page, api, subject["root_id"])["state"] == "active"
    emit(
        "parallel",
        ids=[s["instance_id"] for s in subjects],
        roots=[s["root_id"] for s in subjects],
        files=files,
    )
    current = held_input(page, db, api, subjects, emit, out)
    changed = revise(page, stale, api, current, emit, out)
    stale.close()
    reuse(page, api, first, changed, emit, out)
    still = snapshot(page, api, first["root_id"])
    assert still["state"] == "active" and still["message"] == first["message"]
    cancel = next(a for a in still["allowed_actions"] if a["command"] == "cancel")
    assert (
        page.request.post(
            api + "tasks/" + first["root_id"] + "/cancel",
            data=cancel,
            headers=HEADERS | {"Idempotency-Key": uuid4().hex},
        ).status
        == 200
    )
    same_thread(page, api, db, emit, out)


def run(tag, base=None):
    out = lab.OUT / tag
    out.mkdir(parents=True)
    with (
        environment(tag) as (url, db, key, emit),
        lab.client(url) as owner,
        sync_playwright() as play,
        play.chromium.launch() as browser,
    ):
        member = credentials("member")
        prepare(db, owner, url, key, credentials("staff"), member)
        emit("browser", chromium=browser.version, synthetic_executor=True)
        page = sign_in(browser, url, member)
        if base:
            previous = edition(browser, url, member, Path(base), emit, "baseline")
            timings({"candidate": page, "baseline": previous}, emit)
            previous.close()
        stale = sign_in(browser, url, member)
        stale.set_viewport_size({"width": 390, "height": 844})
        verify(page, stale, url + "/api/v1/", db, emit, out)
        page.close()


if __name__ == "__main__":
    run(*sys.argv[1:])
