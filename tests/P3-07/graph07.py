"""Exercise the three graph stop scopes against a real dependency and a live question."""

from concurrent.futures import ThreadPoolExecutor
from time import perf_counter

from browser07 import OUT, api, button, sign_in
from playwright.sync_api import expect, sync_playwright
from scenario07 import (
    ask,
    delegate,
    drive,
    emit,
    guide,
    members,
    reply,
    request,
    rows,
    setup,
    step,
    write,
)


def exercise(state):
    setup(state)
    a, b = state.refs
    root = delegate(
        state,
        step("甲仓", a),
        step("待甲", b, start_after=[{"index": 1}]),
        step("乙仓", b),
        step("备份", a),
    )
    parent, first, blocked, brother, extra = [tid for tid, _ in rows(state, root)]
    path = f"tasks/{root}"
    ask(state, root, "先核对甲仓数量")
    snapshot = request(state.user, path)
    (q,) = snapshot["questions"]
    assert q["task_id"] == str(first)
    write(state.user, path + "/guides", guide(q, snapshot["stop_epoch"], "逐箱清点"))
    with (
        sync_playwright() as pw,
        api() as (url, _),
        pw.chromium.launch() as browser,
        ThreadPoolExecutor(1) as pool,
    ):
        page = sign_in(browser, url, state.accounts["member"])
        page.goto(url + "/?task=" + root)
        button(page, "查看关系").click()
        modal = page.get_by_role("dialog", name="任务详情")
        button(modal, "键盘列表").click()
        times = []

        def stop(tid, label, expected):
            modal.locator(f'[data-node="{tid}"]').click()
            side = modal.get_by_test_id("task-side")
            button(side, label).click()
            if label == "取消分支":
                modal.screenshot(path=OUT / "branch.png")
            start = perf_counter()
            with page.expect_response("**/graph/stop") as sent:
                button(side, "确认停止").click()
            assert sent.value.status == 200 and sent.value.json()["stopped"] == list(
                map(str, expected)
            )
            for task in expected:
                assert dict(rows(state, root))[task] == "cancelled"
            times.append(round((perf_counter() - start) * 1000, 2))
            expect(modal.locator(f'[data-node="{tid}"]')).to_contain_text("已取消")

        stop(parent, "停止本次", [parent])
        assert [s for _, s in rows(state, root)] == [
            "cancelled",
            "waiting",
            "waiting",
            "ready",
            "ready",
        ]
        stop(first, "取消分支", [first])
        assert [s for _, s in rows(state, root)] == [
            "cancelled",
            "cancelled",
            "failed",
            "ready",
            "ready",
        ]
        current = request(state.user, path)
        assert not current["questions"] and current["inputs"][0]["state"] == "discarded"
        write(state.user, path + "/replies", reply(q, "过期补答"), 409)
        msg = pool.submit(drive, state, root, "乙仓独立完成").result()
        assert msg.task_id == str(brother)
        button(modal, "刷新任务").click()
        expect(modal.locator(f'[data-node="{brother}"]')).to_contain_text("已完成")
        stop(extra, "停止全部", [extra])
        assert [s for _, s in rows(state, root)] == [
            "cancelled",
            "cancelled",
            "failed",
            "done",
            "cancelled",
        ]
        assert request(state.user, path)["state"] == "cancelled"
        assert state.admin.execute(
            "SELECT count(*) FROM event WHERE task_id=%s AND kind='task.failed'",
            (blocked,),
        ).fetchone() == (1,)
        modal.screenshot(path=OUT / "graph.png")
        emit(
            "graph",
            external_dependency="failed",
            sibling="done",
            discarded_guides=1,
            click_to_revoked_ms=times,
        )


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    with members() as state:
        exercise(state)
    emit("summary", status="PASS")
