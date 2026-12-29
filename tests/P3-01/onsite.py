"""Create a supervisor through the editor and apply its immutable rules to fixed evidence."""

import sys
from dataclasses import replace
from pathlib import Path
from statistics import median
from time import perf_counter

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "P2-14/web"))
from management import click, session
from scopes import API, draft, emit, members, publish, request, write
from app.identity import Rejected
from app.team.policy import Evidence, assess, authorize
from contracts.agents import AgentContent, AgentOptions, TeamBudget


def create(state, name):
    item = write(
        state.owner,
        API,
        dict(
            name=name,
            kind="native",
            model=state.model_ref,
            tools=[{"name": "calculate"}],
        ),
        201,
    )
    publish(state.owner, item["id"], name)
    return item["id"]


def author(page, out):
    click(page, "智能体中心")
    panel = page.locator("dialog.agent-center[open]").first
    click(panel, "空间管理")
    click(panel, "新建空间智能体")
    click(panel, "主管")
    panel.get_by_label("名称", exact=True).fill("汇总主管")
    click(panel, "资源与限制")
    panel.get_by_label("模型", exact=True).select_option(index=1)
    click(panel, "候选编排")
    for title in ("清点", "复核"):
        click(panel, "加入候选 " + title)
    click(panel, "团队约束")
    expect(panel).to_contain_text("最多并行 4 个任务")
    expect(panel).to_contain_text("专家不能继续委派")
    expect(panel.get_by_label("并行上限")).to_have_count(0)
    panel.get_by_label("共同条件").fill("批号，日期")
    click(panel, "添加步骤")
    steps = panel.locator(".team article")
    first = steps.nth(0)
    first.get_by_label("步骤名称").fill("登记")
    first.get_by_label("继承专家授权").uncheck()
    first.get_by_label("calculate").check()
    first.get_by_label("必需输入").fill("地点")
    first.get_by_label("必需输出").fill("数量")
    first.get_by_label("只读").check()
    panel.screenshot(path=out / "policy.png")
    click(panel, "添加步骤")
    final = steps.nth(1)
    final.get_by_label("步骤名称").fill("对照")
    final.get_by_label("登记", exact=True).check()
    final.get_by_label("必需输出").fill("有差异")
    click(final, "添加必需文件")
    final.get_by_label("文件名").fill("结论.txt")
    final.get_by_label("必须包含的内容").fill("依据\n结论")
    final.get_by_label("必须包含的内容").press("Tab")
    final.screenshot(path=out / "step.png")
    click(panel, "保存草稿")
    expect(panel.get_by_text("已保存草稿", exact=True)).to_be_visible()
    click(panel, "版本")
    panel.get_by_label("版本名称").fill("对照初版")
    click(panel, "发布版本")
    expect(panel.get_by_text("已发布版本", exact=True)).to_be_visible()
    return panel


def options(state):
    return AgentOptions.model_validate(request(state.user, API)["options"])


def exercise(state, page, out):
    one, two = [create(state, name) for name in ("清点", "复核")]
    panel = author(page, out)
    owner = state.owner
    (sup,) = [
        x
        for x in request(owner, API)["items"]
        if x["can_edit"] and x["kind"] == "supervisor"
    ]
    path = f"{API}/{sup['id']}"

    def read():
        return request(owner, path + "/releases")["releases"][0]

    published = read()
    doc = AgentContent.model_validate(published["content"])
    assert doc.team.budget.parallel == 4 and doc.team.budget.depth == 1
    first, last = doc.team.steps
    assert first.candidate.id == one and last.candidate.id == two
    assert first.allowed_tools == ["calculate"] and first.read_only
    assert last.depends_on == ["登记"] and last.required_files[0].must_contain == [
        "依据",
        "结论",
    ]
    common = {"批号": "0007", "日期": "01-02"}
    inputs = common | {"地点": "东"}
    delivered = {
        "登记": Evidence(first.candidate, inputs, {"数量": 0}),
        "对照": Evidence(
            last.candidate, common, {"有差异": False}, {"结论.txt": "依据 A 结论 B"}
        ),
    }
    assert not assess(doc, options(state), delivered)
    for invalid in (
        replace(delivered["对照"], inputs={"批号": 7}),
        replace(delivered["对照"], files={"结论.txt": "依据 A"}),
    ):
        assert assess(doc, options(state), delivered | {"对照": invalid})
    rejected = []
    for args in [
        ("登记", last.candidate, set(), inputs),
        ("对照", last.candidate, set(), common),
        ("登记", first.candidate, set(), inputs, TeamBudget(per_expert=1000)),
    ]:
        try:
            authorize(doc, options(state), *args)
        except Rejected as error:
            rejected.append(error.code)
    assert rejected == ["step_mismatch", "prerequisite_missing", "budget_exceeded"]
    assert (
        authorize(doc, options(state), "对照", last.candidate, {"登记"}, common) == last
    )
    emit("policy", accepted=True, rejected=rejected, invalid_evidence=2)
    doc2, tag = draft(owner, sup["id"])
    edit = doc2["content"]
    edit["team"]["budget"]["parallel"] = 1
    edit["team"]["steps"][0]["allowed_tools"] = ["remember"]
    write(owner, path + "/draft", edit, method="PUT", tag=tag)
    write(
        owner, path + "/releases", {"name": "越权"}, 409, tag=draft(owner, sup["id"])[1]
    )
    assert read()["content"] == published["content"]
    timing = [[], []]
    for i in range(5):
        for index in (i % 2, 1 - i % 2):
            agent = [one, sup["id"]][index]
            start = perf_counter()
            request(owner, f"{API}/{agent}/releases")
            timing[index].append(round(1000 * (perf_counter() - start), 2))
    emit(
        "history",
        native_ms=median(timing[0]),
        supervisor_ms=median(timing[1]),
        immutable=True,
    )
    write(owner, f"{API}/{one}/releases/1/disable", {})
    gaps = assess(doc, options(state), delivered)
    assert len(gaps) == 1 and gaps[0].startswith("登记 ")
    assert not read()["available"]
    click(panel, "刷新记录")
    expect(panel.get_by_text(gaps[0], exact=True)).to_be_visible()
    panel.screenshot(path=out / "withdrawn.png")
    assert not state.model.book
    count = state.admin.execute("SELECT count(*) FROM task").fetchone()[0]
    assert count == 0
    emit("revoked", gaps=gaps, tasks=count, posts=len(state.model.book))


def main(tag):
    out = HERE / ".runtime" / tag
    out.mkdir(parents=True, exist_ok=True)
    errors = []
    with members() as state, sync_playwright() as pw, pw.chromium.launch() as browser:
        page = session(state, browser, state.owner)
        page.on("pageerror", lambda e: errors.append(str(e)))
        try:
            exercise(state, page, out)
            assert not errors, errors
        except Exception:
            page.screenshot(path=out / "failure.png")
            print(errors)
            raise
    emit("PASS")


if __name__ == "__main__":
    main(sys.argv[1])
