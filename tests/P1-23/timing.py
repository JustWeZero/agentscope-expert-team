"""Compare recent-conversation selection against the previous shipped Web build."""

import hashlib
import os
import sys
from pathlib import Path
from statistics import median
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "P1-19"), str(HERE.parent / "P1-16")]
from web import button, credentials, lab, prepare, sign_in

lab.OUT = HERE / ".runtime"


def observe(page):
    page.evaluate("""() => {
        document.addEventListener("click", e => {
            if (e.target.closest(".recent-row")) {
                window.begin = performance.now()
                window.elapsed = null
            }
        }, true)
        new MutationObserver(() => {
            if (window.begin && document.querySelector("[data-testid=question]")) {
                window.elapsed = performance.now() - window.begin
                window.begin = null
            }
        }).observe(document.body, {subtree:true, childList:true})
    }""")


def previous(browser, url, member, path, emit):
    files = [path / "index.html", *(path / "assets").iterdir()]
    emit("baseline", web_build={f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in files})
    context = browser.new_context()
    paths = {}
    for file in files:
        route = "/" if file.name == "index.html" else "/assets/" + file.name
        paths[url + route] = file
        context.route(url + route, lambda request: request.fulfill(path=paths[request.request.url]))
    return sign_in(context, url, member)


def measure(name, base=None):
    with (
        patch.dict(os.environ, TASK_ADMISSION_OPEN="1"),
        lab.environment(name) as (url, db, key, emit),
        lab.client(url) as owner,
        sync_playwright() as pw,
    ):
        member = credentials("member")
        prepare(db, owner, url, key, credentials("staff"), member)
        browser = pw.chromium.launch()
        page = sign_in(browser, url, member)
        text = "跟进排队中的任务"
        page.get_by_test_id("message").fill(text)
        page.get_by_test_id("send").click()
        expect(page.get_by_test_id("question")).to_have_text(text)
        pages = {"candidate": page}
        if base:
            pages["baseline"] = previous(browser, url, member, Path(base), emit)
            expect(button(pages["baseline"], "待补充信息")).to_have_count(0)
            expect(button(page, "待补充信息")).to_be_visible()
        for target in pages.values():
            observe(target)
        samples = {label: [] for label in pages}
        for i in range(6):
            for label in (pages if i % 2 else reversed(pages)):
                target = pages[label]
                button(target, "新对话").click()
                expect(target.get_by_test_id("question")).to_have_count(0)
                button(target, text).click()
                expect(target.get_by_test_id("question")).to_have_text(text)
                elapsed = target.evaluate("window.elapsed")
                assert elapsed and elapsed > 0
                emit("recent", page=label, warmup=i == 0, ms=elapsed)
                if i:
                    samples[label].append(elapsed)
        for label, values in samples.items():
            emit("interaction_summary", page=label, browser=browser.version, samples_ms=values, p50_ms=median(values))
        browser.close()


if __name__ == "__main__":
    measure(*sys.argv[1:])
