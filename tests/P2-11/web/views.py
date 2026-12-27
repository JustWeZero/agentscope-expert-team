"""X18. Production browser over a real isolated queue and a fixed branching tree."""

import runpy
import sys
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P2-06/web")]
from operations import (
    HEADERS,
    attach,
    button,
    choose,
    credentials,
    edition,
    environment,
    lab,
    response,
    sign_in,
    snapshot,
    submit,
    timings,
)

from app.catalog.presets import publish
from app.models.broker import Broker, Connection
from app.storage import Scope

lab.OUT = HERE / ".runtime"
tree = runpy.run_path(str(HERE.parent / "server/tree.py"))["seed"]
waiting = runpy.run_path(str(ROOT / "tests/P1-23/server/fixtures.py"))["seed"]
SCOPE = Scope(1, 1, 1, 1)
INPUT = "季度明细.txt"
ANSWER = "用第二批材料"
DRAFT = "这一句留在编辑框内"


def shot(page, out, label):
    assert page.evaluate("""() => Array.from(document.querySelectorAll('dialog[open], .task-side, .map, .filters'))
        .every(el=>el.scrollWidth<=el.clientWidth+1)""")
    page.screenshot(path=out / (label + ".png"), animations="disabled")


def expert(db, name):
    route = Connection(SCOPE, uuid4(), "fixture", name, "deterministic")
    item = publish(
        db,
        SCOPE,
        Broker("deterministic", [(route, None)]),
        route,
        name=name,
        context_limit=8192,
    )
    return (item.resource_id, item.version)


def start(page, url, db):
    api = url + "/api/v1/"
    choose(page, "新建实例")
    attach(page, INPUT)
    first = submit(page, api, "请核对季度收入", {"mode": "new"})
    root = first["root_id"]
    choose(page, "新建实例")
    second = submit(
        page, api, "单独处理本季库存", {"mode": "new"}, first["conversation_id"]
    )
    workers = expert(db, "明细核对")
    nodes = tree(db, int(root), workers, expert(db, "备选复核"))
    wait = waiting(db, root)
    assert db.execute(
        "SELECT task_id FROM question WHERE question_id=%s", (wait,)
    ).fetchone() == (nodes["top"],)
    newest = db.execute(
        """INSERT INTO event(scope_id,task_id,attempt_no,kind)
            SELECT 1,%s,1,'expert.delta' FROM generate_series(1,121) RETURNING event_id""",
        (nodes["left"],),
    ).fetchall()[-1][0]
    page.goto(url + "/?task=" + root + "&view=task")
    expect(page.get_by_test_id("waiting")).to_be_visible()
    return root, second["root_id"], wait, nodes, newest, workers


def graph(page):
    t0 = perf_counter()
    with response(page, "GET", "/graph") as read:
        button(page, "查看关系").click()
    dialog = page.locator("dialog.task-view")
    assert read.value.status == 200, read.value.text()
    expect(dialog.get_by_test_id("task-side")).to_be_visible()
    return dialog, read.value.json(), round((perf_counter() - t0) * 1000, 1)


def inspect(page, root, nodes, newest, workers, emit, out):
    reply = page.get_by_test_id("reply-form").get_by_role("textbox")
    reply.fill(ANSWER)
    card = page.get_by_test_id("task-cards")
    button(card, "任务卡").click()
    expect(card.locator(".cards button")).to_have_count(5)
    shot(page, out, "cards")
    button(card, "任务卡").click()
    expect(card.locator(".cards button")).to_have_count(0)
    modal, data, ms = graph(page)
    assert len(data["nodes"]) == 5 and len(data["edges"]) == 4
    expect(modal.locator(".diagram .node")).to_have_count(5)
    expect(modal).to_contain_text("备选复核")
    expect(modal.locator(".link-list")).to_contain_text("依赖")
    shot(page, out, "dependencies")
    button(modal, "全屏").click()
    expect(modal).to_have_class("agent-center task-view full")
    modal.get_by_label("筛选根任务").select_option(root)
    expect(modal.locator(".diagram .node")).to_have_count(4)
    modal.get_by_label("筛选角色").select_option(str(workers[0]))
    expect(modal.locator(".diagram .node")).to_have_count(3)
    modal.get_by_label("筛选角色").select_option("")
    button(modal, "实例图").click()
    expect(modal.locator(".diagram .node")).to_have_count(3)
    expect(modal.locator(".link-list")).to_contain_text("委派 排队中 ×2")
    shot(page, out, "instances")
    button(modal, "English").click()
    button(modal, "List").click()
    listed = modal.locator(".task-list button")
    listed.first.focus()
    page.keyboard.press("ArrowDown")
    expect(listed.nth(1)).to_be_focused()
    page.keyboard.press("Enter")
    side = modal.get_by_test_id("task-side")
    expect(side).to_have_attribute("data-task", str(nodes["left"]))
    expect(button(side, "Cancel branch")).to_be_enabled()
    page.set_viewport_size({"width": 390, "height": 844})
    shot(page, out, "keyboard")
    page.set_viewport_size({"width": 1280, "height": 820})
    listed.first.click()
    expect(side).to_have_attribute("data-task", str(nodes["top"]))
    button(modal, "中文").click()
    button(modal, "退出全屏").click()
    button(modal, "依赖图").click()
    button(modal, "放大").click()
    button(modal, "放大").click()
    modal.locator(".recent-events summary").click()
    events = modal.locator(".recent-events li")
    expect(events).to_have_count(100)
    expect(events.first).to_have_attribute("data-event", str(newest))
    modal.get_by_test_id("diagram").evaluate("el=>el.scrollLeft=173")
    modal.locator(".map").evaluate("el=>el.scrollTop=198")

    def position():
        return (
            modal.get_by_test_id("diagram").evaluate("el=>el.scrollLeft"),
            modal.locator(".map").evaluate("el=>el.scrollTop"),
            modal.locator("output").inner_text(),
            side.get_attribute("data-task"),
        )

    before = position()
    assert before[:3] == (173, 198, "150%"), before
    shot(page, out, "timeline")
    button(side, INPUT + " · 版本 1").click()
    file = page.get_by_role("dialog", name=INPUT + " · 版本 1")
    expect(file).to_contain_text("核对附件内容。")
    shot(page, out, "preview")
    button(file, "返回任务").click()
    expect(file).to_be_hidden()
    assert position() == before, (position(), before)
    expect(reply).to_have_value(ANSWER)
    button(modal, "关闭任务详情").click()
    expect(card.locator(".cards button")).to_have_count(0)
    expect(reply).to_have_value(ANSWER)
    emit(
        "graph",
        open_ms=ms,
        nodes=5,
        root_nodes=4,
        role_nodes=3,
        instances=3,
        delegation_count=2,
        recent=100,
        newest=newest,
        preview_restored=before,
        english=True,
        keyboard=True,
        viewport=390,
    )


def stop(page, modal, root, nodes, target, scope, label, affected):
    modal.locator(f'[data-node="{nodes[target]}"]').click()
    side = modal.get_by_test_id("task-side")
    expect(side).to_have_attribute("data-task", str(nodes[target]))
    button(side, label).click()
    with response(page, "POST", f"/tasks/{root}/graph/stop") as received:
        button(side, "确认停止").click()
    sent = received.value
    assert sent.status == 200, sent.text()
    body = sent.request.post_data_json
    assert body == {
        "task_id": str(nodes[target]),
        "revision_no": 1,
        "attempt_no": 1,
        "scope": scope,
        "stop_epoch": "0",
    }, body
    assert sent.json()["stopped"] == [
        str(n) for n in sorted(nodes[name] for name in affected)
    ]
    replay = page.request.post(
        sent.url,
        data=body,
        headers=HEADERS | {"Idempotency-Key": sent.request.headers["idempotency-key"]},
    )
    assert replay.status == 200 and replay.json() == sent.json()
    expect(button(side, label)).to_have_count(0)
    return sent.json()["stopped"]


def operate(page, url, root, other, wait, nodes, emit, out):
    with response(page, "POST", f"/tasks/{root}/replies") as reply:
        button(page, "提交回复").click()
    assert reply.value.status == 200, reply.value.text()
    assert reply.value.request.post_data_json["question_id"] == wait
    expect(page.get_by_test_id("reply-form")).to_have_count(0)
    page.get_by_test_id("message").fill(DRAFT)
    modal, _, _ = graph(page)
    button(modal, "键盘列表").click()
    single = stop(page, modal, root, nodes, "right", "attempt", "停止本次", ["right"])
    branch = stop(
        page, modal, root, nodes, "left", "branch", "取消分支", ["left", "leaf"]
    )
    modal.locator(f'[data-node="{nodes["top"]}"]').click()
    button(modal, "停止全部").click()
    shot(page, out, "stop")
    button(modal, "返回").click()
    rest = stop(page, modal, root, nodes, "top", "all", "停止全部", ["top"])
    button(modal, "关闭任务详情").click()
    expect(page.get_by_test_id("message")).to_have_value(DRAFT)
    api = url + "/api/v1/"
    assert snapshot(page, api, root)["state"] == "cancelled"
    assert snapshot(page, api, other)["state"] == "active"
    page.reload()
    expect(page.get_by_test_id("dialogue")).to_have_attribute("data-state", "cancelled")
    modal, view, _ = graph(page)
    assert all(
        n["state"] == "cancelled" if n["root_id"] == root else n["state"] == "ready"
        for n in view["nodes"]
    )
    expect(modal.locator(".diagram .node")).to_have_count(5)
    emit(
        "stopped",
        root=root,
        answered=wait,
        attempt=single,
        branch=branch,
        all_remaining=rest,
        other_active=other,
        replayed=True,
        compose_retained=True,
        refreshed_nodes=5,
    )


def run(tag, base=None):
    out = lab.OUT / tag
    out.mkdir(parents=True)
    with (
        environment(tag) as (url, db, key, emit),
        lab.client(url) as client,
        sync_playwright() as play,
        play.chromium.launch() as browser,
    ):
        account = credentials("operator")
        assert (
            client.post("auth/setup", json=account | {"setup_key": key}).status_code
            == 201
        )
        db.execute("""INSERT INTO queue_policy VALUES(1,1,true,20,2,'sandbox');
        INSERT INTO executor VALUES(gen_random_uuid(),sha256('graph'),1,'direct','sandbox',
            clock_timestamp()+interval '10 minutes',gen_random_uuid(),gen_random_uuid(),true)""")
        expert(db, "简答专家")
        page = sign_in(browser, url, account)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        emit("browser", chromium=browser.version)
        if base:
            old = edition(browser, url, account, Path(base), emit, "baseline")
            timings({"candidate": page, "baseline": old}, emit)
            old.close()
        page.set_viewport_size({"width": 1280, "height": 820})
        root, other, wait, nodes, newest, workers = start(page, url, db)
        inspect(page, root, nodes, newest, workers, emit, out)
        operate(page, url, root, other, wait, nodes, emit, out)
        assert not errors, errors
        page.close()


if __name__ == "__main__":
    run(*sys.argv[1:])
