"""Read a frozen history in PostgreSQL and Chromium while the live task completes."""

import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "P2-07" / "server"))
from versions import chat, emit, environment, lab, request

from app.scheduler import queue


@contextmanager
def _browser(state, root, first_event, frozen):
    errors = []
    requests = []
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1200, "height": 800})
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("request", lambda event: requests.append((event.method, event.url)))
        url = state.url + "/?replay=" + root
        _visit(page, state.user, url, state.url)
        expect(page.get_by_role("heading", name="任务历史回放")).to_be_visible()
        frame = page.get_by_test_id("replay-frame")
        expect(frame).to_have_attribute("data-at", "0")
        page.get_by_role("button", name="下一步").click()
        expect(frame).to_have_attribute("data-at", first_event)
        expect(page.get_by_test_id("replay")).to_have_attribute("data-upper", frozen)
        yield page, browser
        assert not errors, errors
        assert all(
            method == "GET" and "/stream" not in url
            for method, url in requests
            if "/api/v1/" in url
        )


def _visit(page, client, url, origin):
    page.context.add_cookies(
        [
            {
                "name": cookie.name,
                "value": cookie.value,
                "url": origin,
                "httpOnly": True,
            }
            for cookie in client.cookies.jar
        ]
    )
    page.goto(url)


def _inspect(page, first_event, frozen, fresh):
    frame = page.get_by_test_id("replay-frame")
    expect(page.get_by_test_id("replay")).to_have_attribute("data-upper", frozen)
    expect(frame).to_have_attribute("data-at", first_event)
    expect(page.get_by_text("未来文件.md", exact=False)).to_have_count(0)
    expect(page.get_by_text(chat.ANSWER, exact=True)).to_have_count(0)
    page.reload()
    expect(page.get_by_test_id("replay")).to_have_attribute("data-upper", fresh)
    slide = page.get_by_role("slider", name="时间线")
    slide.press("End")
    expect(frame).to_have_attribute("data-at", fresh, timeout=15000)
    expect(page.get_by_text("未来文件.md", exact=False)).to_be_visible()
    expect(page.get_by_text(chat.ANSWER, exact=True)).to_be_visible()
    expect(page.get_by_role("list", name="候选专家")).to_have_count(0)
    page.get_by_label("显示候选").check()
    expect(
        page.get_by_role("list", name="候选专家").get_by_role("listitem")
    ).to_have_count(1)
    page.get_by_role("button", name="读取成果", exact=False).click()
    expect(frame.locator("pre")).to_have_text(chat.ANSWER)
    slide.press("Home")
    expect(frame).to_have_attribute("data-at", "0")
    expect(frame.locator("pre")).to_have_count(0)
    page.get_by_role("combobox", name="回放速度").select_option("4")
    page.get_by_role("button", name="播放", exact=True).click()
    expect(frame).to_have_attribute("data-at", fresh, timeout=15000)


def main(web=False):
    with environment() as state, ExitStack() as opened:
        user = state.user
        target, model = chat.active(state, "chat", True)
        holder = lab.dual.slot(state.admin)
        receipt = request(
            user,
            "tasks",
            chat.command(user, chat.attach(user, target)),
            **{"Idempotency-Key": uuid4().hex},
        )
        root = receipt["root_id"]
        replay = f"tasks/{root}/replay"
        start = perf_counter()
        frozen = request(user, replay + "?limit=1")
        before_ms = (perf_counter() - start) * 1000
        first = frozen["events"][0]["id"]

        def early(upper):
            return request(user, f"{replay}/frame?upper={upper}&at={first}")

        original = early(frozen["upper"])
        assert {f["name"] for f in original["files"]} == {"图.png", "记录.txt"}
        assert not original["results"] and original["attempts"][0]["state"] == "ready"
        assert original["candidates"] == []
        if web:
            replay_page, browser = opened.enter_context(
                _browser(state, root, first, frozen["upper"])
            )
        state.admin.execute(
            """INSERT INTO task_role_candidate(scope_id,task_id,resource_id,version)
            SELECT scope_id,task_id,resource_id,version FROM task WHERE root_id=%s""",
            (int(root),),
        )

        files = request(user, f"files?root_id={root}")["items"]
        (doc,) = [f for f in files if f["name"] == "记录.txt"]
        assert (
            request(
                user,
                f"files/{root}/{doc['file_id']}",
                {"expected_version": 1, "text": "版本二正文"},
            )["version"]
            == 2
        )
        request(
            user,
            f"files/{root}",
            {"name": "未来文件.md", "mime": "text/markdown", "text": "晚到文件"},
            201,
        )
        offer = queue.scan(state.db, holder)
        assert offer and offer.message.root_id == root
        ticket = queue.claim(state.db, holder, offer, timedelta(seconds=120))
        assert ticket and queue.apply(state.db, holder, ticket, "start")

        def response(self, generation, _text, _call, stream):
            lab.original_chat(self, generation, chat.ANSWER, None, stream)

        with (
            patch.object(lab.Handler, "chat", response),
            ThreadPoolExecutor(1) as executor,
        ):
            executor.submit(lab.run, state, ticket).result()
        read_count = len(state.model.book)
        assert request(user, replay + f"?upper={frozen['upper']}&limit=1") == frozen
        assert early(frozen["upper"]) == original
        fresh = request(user, replay)
        assert int(fresh["upper"]) > int(frozen["upper"])
        assert early(fresh["upper"]) | {"upper": frozen["upper"]} == original
        request(
            user,
            f"{replay}/frame?upper={frozen['upper']}&at={fresh['upper']}",
            status=409,
        )
        done = request(
            user, f"{replay}/frame?upper={fresh['upper']}&at={fresh['upper']}"
        )
        assert (
            done["results"][0]["excerpt"] == chat.ANSWER
            and done["attempts"][0]["state"] == "done"
        )
        assert len(done["candidates"]) == 1
        assert {f["name"]: f["version"] for f in done["files"]} == {
            "图.png": 1,
            "记录.txt": 2,
            "未来文件.md": 1,
        }
        scan = "0"
        fetched = []
        samples = []
        while True:
            started = perf_counter()
            event_page = request(
                user, f"{replay}?after={scan}&upper={fresh['upper']}&limit=1"
            )
            samples.append((perf_counter() - started) * 1000)
            fetched.extend(e["id"] for e in event_page["events"])
            scan = event_page["cursor"]
            if not event_page["has_more"]:
                break
        assert fetched == [e["id"] for e in fresh["events"]]
        comparison = {"live": [], "history": []}
        for _ in range(5):
            for name, url in (
                ("live", f"tasks/{root}/events?limit=25"),
                ("history", f"{replay}?upper={fresh['upper']}&limit=25"),
            ):
                started = perf_counter()
                request(user, url)
                comparison[name].append((perf_counter() - started) * 1000)

        with lab.dual.web["client"](state.url) as outsider:
            request(
                outsider,
                "auth/register",
                lab.integration.credentials("replay-outsider"),
                201,
            )
            request(outsider, replay, status=404)
            request(
                outsider,
                f"{replay}/frame?upper={fresh['upper']}&at={first}",
                status=404,
            )
            if web:
                _inspect(replay_page, first, frozen["upper"], fresh["upper"])
                foreign = browser.new_page()
                _visit(foreign, outsider, state.url + "/?replay=" + root, state.url)
                expect(foreign.get_by_role("alert")).to_contain_text(
                    "找不到该任务的回放"
                )
                expect(foreign.get_by_test_id("replay-frame")).to_have_count(0)
                foreign.close()
        missing = (
            event["id"] for event in fresh["events"] if event["kind"] == "expert.delta"
        )
        state.admin.execute(
            "DELETE FROM event WHERE event_id=%s", (int(next(missing)),)
        )
        incomplete = request(user, f"{replay}?upper={fresh['upper']}")
        assert incomplete["incomplete"] and incomplete["upper"] == fresh["upper"]
        request(
            user, "models/" + model["id"] + "/disable", {"version": model["version"]}
        )
        request(user, replay, status=404)
        request(user, f"{replay}/frame?upper={fresh['upper']}&at={first}", status=404)
        if web:
            replay_page.bring_to_front()
            expect(replay_page.get_by_role("alert")).to_contain_text(
                "找不到该任务的回放", timeout=12000
            )
            expect(replay_page.get_by_test_id("replay-frame")).to_have_count(0)
        assert len(state.model.book) == read_count
        assert state.admin.execute(
            "SELECT count(*) FROM model_call JOIN task USING(scope_id,task_id) WHERE root_id=%s",
            (int(root),),
        ).fetchone() == (1,)
        assert state.admin.execute(
            "SELECT count(*) FROM tool_call JOIN task USING(scope_id,task_id) WHERE root_id=%s",
            (int(root),),
        ).fetchone() == (0,)
        emit(
            "replay",
            frozen_upper=frozen["upper"],
            fresh_upper=fresh["upper"],
            pages=len(samples),
            first_page_ms=round(before_ms, 2),
            page_median_ms=round(median(samples), 2),
            comparison_ms={
                name: round(median(timings), 2) for name, timings in comparison.items()
            },
            additional_model_calls=0,
            additional_tool_calls=0,
            early_file_version=1,
            final_file_version=2,
            revoked_http=404,
            late_candidate_hidden=True,
            missing_history_flagged=True,
            chromium=web,
        )
    emit("PASS")


if __name__ == "__main__":
    main("--web" in sys.argv[1:])
