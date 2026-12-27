"""X12. Measure editing and exercise the release API from two production tabs."""

import sys
from contextlib import ExitStack
from pathlib import Path
from statistics import median
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "P2-01/web"))
from verify import (
    Broker,
    Connection,
    button,
    credentials,
    elapsed,
    lab,
    measure,
    new,
    open_center,
    picture,
    publish,
    register,
    response,
    save,
    scope,
)

lab.OUT = HERE / ".runtime"
NAME = "变更核对"


def setup(db, admin, member):
    for label in ("模型甲", "模型乙"):
        route = Connection(
            scope(db, member), uuid4(), "offline", label, "deterministic"
        )
        publish(
            db,
            scope(db, admin),
            Broker("deterministic", [(route, None)]),
            route,
            name=label,
            context_limit=2048,
        )


def measure_edit(page, emit):
    samples = []
    for _ in range(5):
        measure(
            page, "click", "[aria-label=智能体目录]", ".agent-editor input[name=name]"
        )
        page.get_by_role("button", name=NAME).click()
        samples.append(elapsed(page))
        expect(page.get_by_label("名称", exact=True)).to_have_value(NAME)
        button(page, "返回目录").click()
    emit("open_draft", count=5, samples_ms=samples, median_ms=median(samples))


def open_draft(page):
    page.get_by_role("button", name=NAME).click()
    expect(page.get_by_label("名称", exact=True)).to_have_value(NAME)


def changed(sent, revision):
    result = sent.value
    assert result.request.headers["if-match"].startswith('"')
    assert result.status == 200, (result.status, result.text())
    assert result.json()["revision"] == revision
    assert result.headers["etag"] != result.request.headers["if-match"]
    return result.json()["content"]


def edit(page, other, emit, out):
    with response(page, "PUT", "/draft") as first:
        page.get_by_label("提示词", exact=True).fill("先核验来源，再逐项比对。")
    changed(first, 2)
    expect(page.get_by_text("已自动保存")).to_be_visible()
    with response(other, "PUT", "/draft") as second:
        other.get_by_label("提示词", exact=True).fill("按仓库分组，并注明来源。")
        other.get_by_label("输出说明").fill("按风险高低排列差异")
    assert second.value.status == 412
    assert (
        first.value.request.headers["if-match"]
        == second.value.request.headers["if-match"]
    )
    assert second.value.json()["error"]["code"] == "draft_changed"
    expect(other.get_by_label("提示词", exact=True)).to_have_value(
        "按仓库分组，并注明来源。"
    )
    expect(button(other, "保存草稿")).to_be_disabled()
    button(other, "比较修改").click()
    expect(other.get_by_text("先核验来源，再逐项比对。", exact=False)).to_be_visible()
    other.get_by_label("保留我的提示词").uncheck()
    picture(other, out, "compare-conflict", True)
    with response(other, "PUT", "/draft") as merged:
        button(other, "按选择合并到草稿").click()
    content = changed(merged, 3)
    assert merged.value.request.headers["if-match"] == first.value.headers["etag"]
    assert content["instructions"] == "先核验来源，再逐项比对。"
    assert content["output_description"] == "按风险高低排列差异"
    expect(other.get_by_text("已自动保存")).to_be_visible()
    emit(
        "conflict",
        old_revision=1,
        saved_revision=2,
        stale=412,
        local_preserved=True,
        merged_revision=3,
        merged_fields=["instructions", "output_description"],
    )


def entries(page):
    with response(page, "GET", "/releases") as loaded:
        button(page, "版本").click()
    assert loaded.value.status == 200
    expect(button(page, "无工具预览")).to_be_enabled()
    return loaded.value.json()["releases"]


def preview(page, db, emit, out):
    with response(page, "POST", "/preview") as sent:
        button(page, "无工具预览").click()
    assert sent.value.status == 200
    assert sent.value.request.headers["if-match"]
    assert sent.value.json()["revision"] == 3
    expect(page.locator(".preview pre")).to_contain_text("先核验来源，再逐项比对。")
    expect(page.locator(".preview pre")).to_contain_text("按风险高低排列差异")
    counts = db.execute(
        "SELECT (SELECT count(*) FROM tool_call), (SELECT count(*) FROM model_call)"
    ).fetchone()
    assert counts == (0, 0)
    assert page.locator(".releases").bounding_box()["width"] > 750
    picture(page, out, "preview")
    emit("preview", revision=3, tools=counts[0], models=counts[1])


def published(page, version, name, revision):
    page.get_by_label("版本名称").fill(name)
    with (
        response(page, "POST", "/releases") as sent,
        response(page, "GET", "/releases") as refreshed,
    ):
        button(page, "发布版本").click()
    changed(sent, revision)
    expect(page.get_by_text("已发布版本", exact=True)).to_be_visible()
    rows = refreshed.value.json()["releases"]
    assert len(rows) == version and rows[0]["name"] == name.strip()
    assert rows[0]["version"] == version and rows[0]["available"]
    assert rows[0]["source_revision"] == revision - 1
    return rows


def concurrent(tabs, db, agent, emit):
    with ExitStack() as stack:
        sent = [stack.enter_context(response(tab, "POST", "/releases")) for tab in tabs]
        with db.transaction():
            db.execute(
                "SELECT 1 FROM agent_draft WHERE agent_id=%s FOR UPDATE", (agent,)
            )
            for tab in tabs:
                tab.get_by_label("版本名称").fill("  初次核对  ")
                with tab.expect_request(
                    lambda req: req.url.endswith("/releases") and req.method == "POST"
                ):
                    button(tab, "发布版本").click()
    assert (
        sent[0].value.request.headers["if-match"]
        == sent[1].value.request.headers["if-match"]
    )
    codes = [req.value.status for req in sent]
    assert sorted(codes) == [200, 412]
    changed(sent[codes.index(200)], 4)
    page = tabs[codes.index(200)]
    other = tabs[codes.index(412)]
    expect(page.get_by_text("已发布版本", exact=True)).to_be_visible()
    expect(button(other, "比较修改")).to_be_visible()
    expect(button(other, "发布版本")).to_be_disabled()
    button(other, "比较修改").click()
    expect(other.get_by_text("两份内容一致。")).to_be_visible()
    button(other, "返回编辑").click()
    expect(other.get_by_label("版本名称")).to_have_value("  初次核对  ")
    assert db.execute(
        "SELECT source_revision,name FROM agent_publication WHERE agent_id=%s", (agent,)
    ).fetchall() == [(3, "初次核对")]
    emit("duplicate_publish", source_revision=3, status=codes, publication_count=1)
    other.close()
    return page


def edit_during_save(page, db, agent, emit):
    button(page, "基本信息").click()
    prompt = page.get_by_label("提示词", exact=True)
    with response(page, "PUT", "/draft") as sent, db.transaction():
        db.execute("SELECT 1 FROM agent_draft WHERE agent_id=%s FOR UPDATE", (agent,))
        with page.expect_request(
            lambda req: req.url.endswith("/draft") and req.method == "PUT"
        ):
            prompt.fill("核对仓库。")
        prompt.fill("核对仓库。标注风险。")
    with response(page, "PUT", "/draft") as followup:
        assert changed(sent, 8)["instructions"] == "核对仓库。"
    assert changed(followup, 9)["instructions"] == "核对仓库。标注风险。"
    assert followup.value.request.headers["if-match"] == sent.value.headers["etag"]
    expect(prompt).to_have_value("核对仓库。标注风险。")
    expect(page.get_by_text("已自动保存")).to_be_visible()
    emit("edited_while_saving", saved_revisions=[8, 9], final_input_retained=True)


def verify(page, db, emit, url, agent, choices, out):
    other = page.context.new_page()
    other.set_default_timeout(10000)
    other.goto(url)
    open_center(other)
    open_draft(page)
    open_draft(other)
    edit(page, other, emit, out)
    button(page, "返回目录").click()
    open_draft(page)
    assert entries(page) == entries(other) == []
    preview(page, db, emit, out)
    page = concurrent([page, other], db, agent, emit)
    first = entries(page)
    assert first[0]["content"]["model"] == choices[0]["ref"]
    button(page, "资源与限制").click()
    with response(page, "PUT", "/draft") as saved:
        page.get_by_label("模型", exact=True).select_option(index=2)
    assert changed(saved, 5)["model"] == choices[1]["ref"]
    assert len(entries(page)) == 1
    rows = published(page, 2, "切换模型乙", 6)
    v2, v1 = rows
    assert (
        v1["content"] == first[0]["content"]
        and v2["content"]["model"] == choices[1]["ref"]
    )
    assert v1["resource_id"] and v2["resource_id"]
    earliest = page.get_by_role("article", name="第 1 版")
    button(earliest, "比较草稿").click()
    for choice in choices:
        expect(earliest).to_contain_text(choice["label"])
    earliest.scroll_into_view_if_needed()
    picture(page, out, "compare-release")
    emit(
        "version_history",
        models=[v["content"]["model"] for v in (v1, v2)],
        source_revisions=[3, 5],
        published_revisions=[4, 6],
    )
    page.once("dialog", lambda d: d.accept())
    with response(page, "POST", "/1/disable") as disabled:
        button(earliest, "停用").click()
    assert disabled.value.status == 200
    expect(earliest.get_by_text("已停用")).to_be_visible()
    expect(button(earliest, "停用")).to_have_count(0)
    expect(page.get_by_text("已停用版本", exact=True)).to_be_visible()
    page.once("dialog", lambda d: d.accept())
    with response(page, "POST", "/1/restore") as restored:
        button(earliest, "还原为草稿").click()
    assert changed(restored, 7) == v1["content"]
    expect(page.get_by_text("已还原为草稿", exact=True)).to_be_visible()
    expect(earliest.get_by_text("已停用")).to_be_visible()
    picture(page, out, "restored", True)
    button(page, "资源与限制").click()
    expect(
        page.get_by_label("模型", exact=True).locator("option:checked")
    ).to_contain_text(choices[0]["label"])
    edit_during_save(page, db, agent, emit)
    button(page, "返回目录").click()
    expect(page.get_by_role("button", name=NAME)).to_have_count(2)
    emit(
        "restore",
        source_version=1,
        revision=7,
        model=choices[0]["ref"],
        valid_versions=[2],
    )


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
        registration, member = register(browser, url, "author")
        context = browser.new_context(
            viewport=registration.viewport_size,
            storage_state=registration.context.storage_state(),
        )
        registration.close()
        page = context.new_page()
        page.set_default_timeout(10000)
        setup(db, admin.json(), member)
        page.goto(url)
        choices = open_center(page)["options"]["models"]
        assert len(choices) == 2
        new(page, "native", NAME)
        button(page, "资源与限制").click()
        page.get_by_label("模型", exact=True).select_option(index=1)
        created = save(page)
        button(page, "返回目录").click()
        measure_edit(page, emit)
        if not tag.startswith("baseline"):
            verify(page, db, emit, url, created["id"], choices, out)


if __name__ == "__main__":
    run(sys.argv[1])
