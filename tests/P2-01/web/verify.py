"""X11. Exercise the production UI against a disposable, same-origin API."""

import sys
from pathlib import Path
from statistics import median
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "P1-16"))
import lab
from auth import credentials
from onsite import button

from app.catalog.presets import publish
from app.models.broker import Broker, Connection
from app.storage import Scope

lab.OUT = HERE / ".runtime"
HEADERS = {"X-Requested-With": "aet-web"}
AGENTS = "/api/v1/agents"
PRESET = "资料核验员"
KINDS = {"native": "原生专家", "external": "外部专家", "supervisor": "主管"}


def register(browser, url, name):
    page = browser.new_page(viewport={"width": 1366, "height": 850})
    page.set_default_timeout(10000)
    result = page.request.post(
        url + "/api/v1/auth/register", data=credentials(name), headers=HEADERS
    )
    assert result.status == 201 and result.json()["role"] == "member"
    return page, result.json()


def scope(db, who):
    return Scope(
        *db.execute(
            """
        SELECT scope_id,org_id,workspace_id,principal_id FROM membership
        WHERE org_id=%s AND workspace_id=%s AND principal_id=%s AND enabled""",
            (who["org_id"], who["workspace_id"], who["principal_id"]),
        ).fetchone()
    )


def seed(db, owner, member):
    route = Connection(
        scope(db, member), uuid4(), "offline", "fixture", "deterministic"
    )
    return publish(
        db,
        scope(db, owner),
        Broker("deterministic", [(route, None)]),
        route,
        name=PRESET,
        context_limit=2048,
    )


def response(page, method, suffix):
    return page.expect_response(
        lambda r: r.request.method == method and r.url.endswith(suffix)
    )


def open_center(page):
    with response(page, "GET", AGENTS) as sent:
        button(page, "智能体中心").click()
    assert sent.value.status == 200
    expect(button(page, "新建智能体")).to_be_enabled()
    return sent.value.json()


def save(page, method="POST", status=201):
    with response(page, method, AGENTS if method == "POST" else "/draft") as sent:
        button(page, "保存草稿").click()
    result = sent.value
    assert result.status == status, (result.status, result.text())
    if method == "POST":
        assert result.request.headers["idempotency-key"]
    else:
        assert result.request.headers["if-match"].startswith('"')
    if status < 300:
        expect(page.get_by_text("已保存草稿", exact=True)).to_be_visible()
    return result.json()


def picture(page, out, name, narrow=False):
    if narrow:
        page.set_viewport_size({"width": 390, "height": 844})
    dialog = page.get_by_role("dialog")
    assert dialog.evaluate("""root => [root,...root.querySelectorAll('.agent-body, .agent-heading, .editor-tabs')]
        .every(x => x.scrollWidth <= x.clientWidth + 1)""")
    page.screenshot(path=out / (name + ".png"), animations="disabled")
    if narrow:
        page.set_viewport_size({"width": 1366, "height": 850})


def new(page, kind, title):
    button(page, "新建智能体").click()
    button(page, KINDS[kind]).click()
    page.get_by_label("名称", exact=True).fill(title)
    page.get_by_label("职责", exact=True).fill("核对两个仓库的变更")
    page.get_by_label("输入说明").fill("两个仓库的版本清单")
    page.get_by_label("输出说明").fill("逐项说明差异和风险")
    page.get_by_label("提示词", exact=True).fill("只使用已授权的资料。")


def measure(page, event, selector, match):
    page.evaluate(
        """([event, selector, match]) => {
        window.elapsed = null
        document.querySelector(selector).addEventListener(event, () => {
           const start = performance.now()
           function frame() {
             if (document.querySelectorAll(match).length === 1) window.elapsed = performance.now() - start
             else requestAnimationFrame(frame)
           }
           requestAnimationFrame(frame)
        }, {capture:true, once:true})
    }""",
        [event, selector, match],
    )


def elapsed(page):
    page.wait_for_function("window.elapsed !== null")
    return page.evaluate("window.elapsed")


def candidates(page, native, external, emit, out):
    button(page, "候选编排").click()
    view = page.get_by_test_id("candidate-view")
    search = page.get_by_label("搜索候选")
    search.fill(native)
    button(page, "加入候选 " + native).click()
    search.fill(external)
    button(page, "加入候选 " + external).click()
    search.fill("不匹配任何专家")
    expect(view.locator("li")).to_have_count(2)
    search.clear()
    samples = []
    for trial in range(5):
        for label, target in [("列表", "list"), ("画布", "canvas")]:
            measure(
                page,
                "click",
                "[aria-label=候选视图]",
                f"[data-testid=candidate-view].{target} li:nth-child(2)",
            )
            button(page, label).click()
            samples.append(elapsed(page))
            expect(view.locator("li").nth(0)).to_contain_text(native)
            expect(view.locator("li").nth(1)).to_contain_text(external)
    emit("view", samples_ms=samples, median_ms=median(samples))
    if out:
        picture(page, out, "canvas")
    button(page, "列表").click()
    button(page, "下移候选 1").press("Alt+ArrowDown")
    expect(view.locator("li").nth(0)).to_contain_text(external)
    view.locator("summary").last.press("Enter")
    expect(view.locator("dl").last).to_be_visible()
    expect(view.locator("dl").last).to_contain_text("保存记忆")
    if out:
        picture(page, out, "keyboard-narrow", True)
    button(page, "权限范围").click()
    expect(
        page.get_by_text("可写对象", exact=True).filter(visible=True)
    ).to_be_visible()


def create_three(page, url, name, emit, out=None):
    own = {}
    labels = {
        "native": name + "变更分析",
        "external": name + "资料检索",
        "supervisor": name + "审查主管",
    }
    for kind, label in labels.items():
        new(page, kind, label)
        if kind == "supervisor":
            page.get_by_label("设为我的默认主管").check()
        button(page, "资源与限制").click()
        page.get_by_label("超时时间（秒）").fill("120")
        if kind == "external":
            expect(page.get_by_label("外部连接", exact=True)).to_be_visible()
            expect(page.get_by_label("添加工具")).to_have_count(0)
        else:
            page.get_by_label("最大输出词元数").fill("512")
            if kind == "native":
                page.get_by_label("添加工具").select_option("native:calculate")
                page.get_by_label("添加工具").select_option("native:remember")
                if out:
                    page.get_by_label("模型", exact=True).select_option(index=1)
                    picture(page, out, "resources")
            elif kind == "supervisor":
                candidates(page, labels["native"], labels["external"], emit, out)
        key = save(page)["id"]
        own[kind] = key
        draft = page.request.get(url + AGENTS + "/" + key + "/draft")
        assert draft.status == 200
        data = draft.json()
        content = data["content"]
        assert (
            data["kind"],
            content["name"],
            content["limits"]["timeout_seconds"],
        ) == (kind, label, 120)
        if kind == "native":
            assert content["tools"] == [{"name": "calculate"}, {"name": "remember"}]
            if out:
                assert content["model"]["origin"] == "preset"
        elif kind == "supervisor":
            assert content["is_default"] and content["candidates"] == [
                {"origin": "personal", "id": own[k], "version": None}
                for k in ("external", "native")
            ]
        button(page, "返回目录").click()
        emit("created", owner=name, kind=kind, id=key, revision=data["revision"])
    return own


def search_catalog(page, count, emit):
    search = page.get_by_label("搜索智能体")
    rows = page.get_by_role("list", name="智能体目录").locator("li")
    expect(rows).to_have_count(count)
    times = []
    for _ in range(5):
        measure(
            page,
            "input",
            "[aria-label=搜索智能体]",
            "[aria-label=智能体目录] li",
        )
        search.fill(PRESET)
        times.append(elapsed(page))
        expect(rows).to_have_count(1)
        search.clear()
        expect(rows).to_have_count(count)
    emit("search", size=count, samples_ms=times, median_ms=median(times))


def edit_long_name(page, out, emit):
    page.get_by_role("button", name="甲变更分析").click()
    field = page.get_by_label("名称", exact=True)
    expect(field).to_have_value("甲变更分析")
    title = "清单核验" * 20
    field.fill(title)
    updated = save(page, method="PUT", status=200)
    assert updated["content"]["name"] == title and updated["revision"] == 2
    assert updated["permissions"]["writable_objects"]
    button(page, "权限范围").click()
    expect(page.get_by_text("本人的专家记忆", exact=True)).to_be_visible()
    button(page, "返回目录").click()
    expect(page.get_by_role("button", name=title)).to_be_visible()
    picture(page, out, "long-name", True)
    emit("updated", revision=updated["revision"], name_length=len(title), width=390)


def run(tag):
    out = lab.OUT / tag
    out.mkdir(parents=True)
    with (
        lab.environment(tag) as (url, db, key, emit),
        lab.client(url) as owner,
        sync_playwright() as pw,
        pw.chromium.launch() as browser,
    ):
        admin = owner.post("auth/setup", json=credentials("owner") | {"setup_key": key})
        assert admin.status_code == 201
        a, alice = register(browser, url, "alice")
        b, _ = register(browser, url, "bob")
        seed(db, admin.json(), alice)
        writes = []
        issues = []
        for page in (a, b):
            page.on("pageerror", lambda error: issues.append(str(error)))
            page.on(
                "request",
                lambda request: (
                    writes.append(request.method)
                    if request.method == "POST" and request.url.endswith(AGENTS)
                    else None
                ),
            )
            page.goto(url)
            expect(page.get_by_test_id("current-space")).to_have_text("公共空间")
        a.locator(".conversation textarea").fill("保留我的提问")
        first = open_center(a)
        assert any(i["name"] == PRESET and not i["can_edit"] for i in first["items"])
        a.get_by_role("button", name=PRESET).click()
        expect(a.get_by_role("heading", name="智能体详情")).to_be_visible()
        expect(button(a, "保存草稿")).to_have_count(0)
        button(a, "返回智能体目录").click()
        assert not open_center(b)["items"]
        expect(b.get_by_text("当前空间暂无智能体")).to_be_visible()
        created = create_three(a, url, "甲", emit, out)
        other = create_three(b, url, "乙", emit)
        for page, own, foreign in [(a, created, other), (b, other, created)]:
            rows = page.request.get(url + AGENTS).json()["items"]
            assert {i["id"] for i in rows if i["can_edit"]} == set(own.values())
            for key in foreign.values():
                assert (
                    page.request.get(url + AGENTS + "/" + key + "/draft").status == 404
                )
        emit("isolation", foreign_drafts=6, status=404, browser_posts=len(writes))
        assert len(writes) == 6 and not issues, issues
        picture(a, out, "directory")
        search_catalog(a, 4, emit)
        edit_long_name(a, out, emit)
        a.get_by_label("来源", exact=True).select_option("personal")
        a.get_by_label("智能体类型").select_option("supervisor")
        expect(a.get_by_role("list", name="智能体目录").locator("li")).to_have_count(1)
        button(a, "关闭智能体中心").click()
        expect(a.locator(".conversation textarea")).to_have_value("保留我的提问")
        assert len(writes) == 6 and not issues, issues
        emit("switching", preserved=True, extra_creates=0, browser=browser.version)


if __name__ == "__main__":
    run(sys.argv[1])
