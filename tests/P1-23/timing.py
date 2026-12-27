"""Compare recent-conversation selection against the previous shipped Web build."""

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


def measure(name):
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
        samples = []
        for i in range(6):
            button(page, "新对话").click()
            expect(page.get_by_test_id("question")).to_have_count(0)
            button(page, text).click()
            expect(page.get_by_test_id("question")).to_have_text(text)
            elapsed = page.evaluate("window.elapsed")
            assert elapsed and elapsed > 0
            emit("recent", warmup=i == 0, ms=elapsed)
            if i:
                samples.append(elapsed)
        emit("interaction_summary", browser=browser.version, samples_ms=samples, p50_ms=median(samples))
        browser.close()


if __name__ == "__main__":
    measure(sys.argv[1])
