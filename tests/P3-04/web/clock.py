"""Answer and cancel a durable wait through the production build after a cold restart."""

import argparse
import os
import runpy
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path[:0] = [str(ROOT), str(HERE.parent / "server")]

from budget import age_wait, freeze, reply_to, sandbox_run
from controls import BASE, key, snapshot, submit
from controls import expect as check
from lifecycle import LOCAL, emit
from retained_wait import read_archive, restore

from app.scheduler import queue

sys.path.insert(0, str(ROOT / "tests/P1-07"))
server = runpy.run_path(str(ROOT / "tests/P1-07/run.py"))["server"]


@contextmanager
def opened(browser, user, root):
    with server(os.environ["DATABASE_URL"], uuid4().hex) as url:
        page = browser.new_page(viewport={"width": 1180, "height": 920})
        try:
            page.context.add_cookies(
                [
                    {"name": c.name, "value": c.value, "url": url, "httpOnly": True}
                    for c in user.cookies.jar
                ]
            )
            page.goto(url + "/?task=" + root)
            yield page
        finally:
            page.context.close()


def expired(page, user, owner, db, task, output):
    rid, version = owner.execute(
        "SELECT resource_id,version FROM task WHERE scope_id=1 AND task_id=%s",
        (int(task),),
    ).fetchone()
    LOCAL["register_slot"](owner)
    expert = SimpleNamespace(resource_id=rid, version=version)
    root = check(submit(user, expert, message="查看排队超时原因"))["root_id"]
    freeze(owner, root)
    owner.execute(
        """UPDATE team_interval SET began_at=began_at-interval '16 minutes'
           WHERE (scope_id,root_id,phase)=(1,%s,'queue') AND ended_at IS NULL""",
        (int(root),),
    )
    assert queue.expire_budgets(db) == 1
    page.goto(page.url.split("?")[0] + "?task=" + root)
    panel = page.get_by_test_id("team-budget")
    panel.get_by_text("停止记录", exact=True).click()
    expect(panel.get_by_text("排队时间耗尽")).to_be_visible()
    expect(panel.get_by_text("执行前")).to_be_visible()
    panel.screenshot(path=output / "expired.png")


def exercise(browser, folder, output, action):
    record = read_archive(folder)
    root = record["root_id"]
    with restore(folder, record) as (user, owner, db, gateway, store, model):
        age_wait(owner, root)
        state = snapshot(user, root)
        (question,) = state["questions"]
        clocks = state["team_budget"]["elapsed"]
        assert (
            clocks["user_ms"] > 86400000
            and clocks["active_ms"] == record["active_ms_before"]
        )
        assert owner.execute("SELECT count(*) FROM active_leases").fetchone() == (0,)
        with opened(browser, user, root) as page:
            panel = page.get_by_test_id("team-budget")
            for label in (
                "排队",
                "主动执行",
                "等用户",
                "等外部作业",
                "目标剩余主动时间",
                "本次尝试剩余主动时间",
                "本任务剩余重试",
            ):
                expect(panel.get_by_text(label, exact=True)).to_be_visible()
            expect(panel.get_by_text("3 次", exact=True)).to_be_visible()
            form = page.get_by_test_id("reply-form")
            expect(form).to_contain_text("请确认地区")
            form.locator("textarea").fill("华北")
            panel.scroll_into_view_if_needed()
            expect(panel.get_by_text("等用户", exact=True)).to_be_in_viewport()
            expect(panel).to_contain_text("小时")
            page.screenshot(path=output / "waiting.png", animations="disabled")
            with page.expect_response(
                lambda res: (
                    res.request.method == "POST"
                    and res.url.endswith(f"/tasks/{root}/{action}")
                )
            ) as sent:
                if action == "cancel":
                    page.get_by_test_id("cancel").click()
                else:
                    form.get_by_role("button", name="提交回复").click()
            assert sent.value.status == 200
            if action == "cancel":
                expect(page.get_by_text("已取消生成", exact=True)).to_be_visible()
                assert snapshot(user, root)["state"] == "cancelled"
                assert not model.book
                assert queue.scan(db, LOCAL["register_slot"](owner)) is None
            else:
                # Playwright drives its own event loop on the browser thread.
                with ThreadPoolExecutor(1) as pool:
                    ticket = pool.submit(
                        sandbox_run, owner, db, gateway, store, root, "done"
                    ).result()
                assert ticket.offer.message.task_id == record["task_id"]
                assert (
                    ticket.offer.lease_epoch == "2"
                    and ticket.offer.message.attempt_no == 1
                )
                assert len(model.book) == 1 and "华北" in str(model.book[0]["messages"])
                expect(page.get_by_test_id("answer")).to_have_text(
                    "受控任务完成。", timeout=15000
                )
            expect(form).to_have_count(0)
            assert not snapshot(user, root)["questions"]
            check(
                user.post(
                    f"{BASE}/tasks/{root}/replies",
                    json=reply_to(question),
                    headers=key(),
                ),
                409,
                "stale_action",
            )
            panel.scroll_into_view_if_needed()
            page.screenshot(path=output / f"{action}.png", animations="disabled")
            emit(
                "browser_wait",
                action=action,
                browser=browser.version,
                stale_reply=409,
                simulated_user_ms=clocks["user_ms"],
                active_ms=clocks["active_ms"],
                model_calls=len(model.book),
            )
            if action == "cancel":
                expired(page, user, owner, db, record["task_id"], output)
                emit("queue_expiry_ui", step="执行前", reason="排队时间耗尽")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / ".runtime/P3-04/browser")
    args = parser.parse_args()
    args.output.mkdir(exist_ok=True, parents=True)
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        for action in ("cancel", "replies"):
            exercise(browser, args.archive.resolve(), args.output, action)
    emit("summary", status="PASS")


if __name__ == "__main__":
    main()
