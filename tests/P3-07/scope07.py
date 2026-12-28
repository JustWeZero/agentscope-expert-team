"""Invalidate an open inbox and compare the shared single-question path in two Web builds."""

from concurrent.futures import ThreadPoolExecutor
from statistics import median

from browser07 import api, button, sign_in
from playwright.sync_api import expect, sync_playwright
from scenario07 import (
    ROOT,
    ask,
    emit,
    members,
    reply,
    request,
    setup,
    stop,
    submit,
    write,
)


def open_inbox(page, url, q):
    page.goto(url)
    expect(page.get_by_test_id("pending-count")).to_have_text("1")
    button(page, "待补充信息").click()
    inbox = page.get_by_role("dialog", name="待补充信息")
    entry = inbox.get_by_role("button").filter(has_text=q["text"])
    expect(entry).to_be_visible()
    return entry


def compare(browser, url, user, q):
    pages = {}
    samples = {"base": [], "candidate": []}
    for label, path in (
        ("base", ROOT / ".runtime/P3-07/base/web/dist"),
        ("candidate", ROOT / "web/dist"),
    ):
        ctx = browser.new_context()
        for file in (path / "index.html", *(path / "assets").iterdir()):
            route = "/" if file.name == "index.html" else "/assets/" + file.name
            ctx.route(
                url + route, lambda route, request, file=file: route.fulfill(path=file)
            )
        pages[label] = sign_in(ctx, url, user)
    for i in range(6):
        for label in pages if i % 2 else reversed(pages):
            page = pages[label]
            entry = open_inbox(page, url, q)
            page.evaluate("""() => {
                document.addEventListener('click', () => window.started=performance.now(), {capture:true,once:true})
                document.addEventListener('focusin', e => {
                    if (e.target.matches('[id^="reply-"]')) window.elapsed=performance.now()-window.started
                })
            }""")
            entry.click()
            expect(page.get_by_label(q["text"], exact=True)).to_be_focused()
            elapsed = page.evaluate("window.elapsed")
            assert elapsed > 0
            if i:
                samples[label].append(round(elapsed, 2))
    for label, values in samples.items():
        emit(
            "locate",
            build=label,
            browser=browser.version,
            ms=values,
            p50=median(values),
        )
        pages[label].context.close()


def exercise(state):
    setup(state)
    user = state.user
    member = state.accounts["member"]
    with (
        sync_playwright() as pw,
        api() as (url, _),
        pw.chromium.launch() as browser,
        ThreadPoolExecutor(1) as pool,
    ):
        page = sign_in(browser, url, member)
        for change in ("cancel", "revise", "delete", "revoke"):
            root, _ = submit(state, state.direct)
            pool.submit(ask, state, root, "仅当前空间的待答内容" + change).result()
            path = f"tasks/{root}"
            view = request(user, path)
            (q,) = view["questions"]
            entry = open_inbox(page, url, q)
            if change == "cancel":
                compare(browser, url, member, q)
            if change in ("cancel", "revise"):
                action = next(
                    x for x in view["allowed_actions"] if x["command"] == change
                )
                if change == "revise":
                    action["message"] = "改为仅统计乙仓"
                write(user, path + "/" + change, action)
                if change == "revise":
                    new = request(user, path)
                    assert not new["questions"] and new["revision_no"] == 2
                    stop(state, root, new["task"]["task_id"], "all")
            elif change == "delete":
                assert (
                    user.delete("conversations/" + view["conversation_id"]).status_code
                    == 204
                )
            else:
                state.admin.execute(
                    "UPDATE membership SET enabled=false WHERE scope_id=(SELECT scope_id FROM root_task WHERE root_id=%s)",
                    (int(root),),
                )
            page.evaluate("window.dispatchEvent(new Event('focus'))")
            expect(page.get_by_test_id("pending-count")).to_have_count(0)
            expect(entry).to_have_count(0)
            expect(page.get_by_text(q["text"], exact=False)).to_have_count(0)
            inbox = user.get("questions")
            assert q["text"] not in inbox.text
            if change == "revoke":
                # A signed-in user whose public membership disappears is moved
                # to the remaining personal workspace by identity.authenticate.
                assert request(user, "auth/me")["workspace_id"] != state.public
                assert inbox.status_code == 200 and inbox.json()["questions"] == []
                assert user.get(path).status_code in {401, 403, 404}
            else:
                assert inbox.json()["questions"] == []
                write(
                    user,
                    path + "/replies",
                    reply(q, "迟到的答复"),
                    404 if change == "delete" else 409,
                )
            emit("expired", change=change, visible=0, inbox_status=inbox.status_code)


if __name__ == "__main__":
    with members() as state:
        exercise(state)
    emit("summary", status="PASS")
