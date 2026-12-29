"""Measure first usable paint of one offline document in five fresh Chromium profiles."""

import json
import sys
from pathlib import Path
from statistics import median

from playwright.sync_api import sync_playwright

site = Path(sys.argv[1]).resolve()
url = (site / "index.html").as_uri()
spec = json.loads((site / "openapi.json").read_text("utf-8"))
expected = sum(len(group) for group in spec["paths"].values())
out = site.parent
samples = []
with sync_playwright() as pw:
    for i in range(5):
        browser = pw.chromium.launch()
        context = browser.new_context(
            offline=True, viewport={"width": 1360, "height": 896}
        )
        requests = []
        errors = []
        context.on("request", lambda request, seen=requests: seen.append(request.url))
        page = context.new_page()
        page.set_default_timeout(5000)
        page.on("pageerror", lambda error, log=errors: log.append(str(error)))
        page.on(
            "console",
            lambda msg, log=errors: (
                log.append(msg.text) if msg.type == "error" else None
            ),
        )
        page.goto(url)
        timing = page.evaluate("""async () => {
          await new Promise((resolve, reject) => {
            const timer = setTimeout(() => reject(Error("No first paint")), 4000);
            const observer = new PerformanceObserver(entries => {
              if (entries.getEntriesByName("first-contentful-paint").length) {
                clearTimeout(timer);
                observer.disconnect();
                resolve();
              }
            });
            observer.observe({type:"paint", buffered:true});
          });
          const n = performance.getEntriesByType('navigation')[0];
          const paint = performance.getEntriesByName("first-contentful-paint")[0].startTime;
          return {usable_ms:Math.max(paint,n.domContentLoadedEventEnd), dom_ms:n.domContentLoadedEventEnd, file_ms:n.responseEnd,
                  painted:performance.getEntriesByType('paint').map(p=>[p.name,p.startTime]),
                  resources:performance.getEntriesByType('resource').map(r=>r.name)};
        }""")
        assert page.locator("html").get_attribute("data-ready") == "true"
        assert page.locator("#total").inner_text() == str(expected)
        assert page.get_by_text("查找接口 →").is_enabled()
        if i == 4:
            context.tracing.start(screenshots=True, snapshots=True)
            page.screenshot(path=out / "guide.png")
        page.locator("#jump").click()
        assert page.locator(".route").count() == expected
        page.locator("#query").fill("/tasks/{root_id}/stream")
        page.locator("#method").select_option("GET")
        page.locator("#params input").first.fill("42")
        assert (
            page.locator("#url").inner_text()
            == spec["servers"][0]["url"].rstrip("/") + "/api/v1/tasks/42/stream"
        )
        assert "text/event-stream" in page.locator("#schema").inner_text()
        if i == 4:
            page.screenshot(path=out / "reference.png")
        page.locator("#query").fill("no-such-route")
        assert page.locator("#detail").is_hidden()
        page.locator("#query").fill("POST /api/v1/tasks")
        page.locator("#method").select_option("POST")
        page.get_by_text("模式 · Submit", exact=True).click()
        assert "fingerprint" in page.locator("#schema").inner_text()
        if i == 4:
            with page.expect_download() as event:
                page.locator("#save").click()
            assert json.loads(event.value.path().read_text("utf-8")) == spec
            page.locator("nav").get_by_text("客户端示例").click()
            for title in ("Python", "Node.js", "cURL", "反向代理"):
                page.locator("#choices").get_by_text(title).click()
                with page.expect_download() as event:
                    page.locator("#download").click()
                file = event.value.suggested_filename
                assert event.value.path().read_text("utf-8") == Path(
                    "examples", file
                ).read_text("utf-8")
            page.set_viewport_size({"width": 390, "height": 844})
            page.locator("nav").get_by_text("接入指南").click()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path=out / "phone.png")
            context.tracing.stop(path=out / "browser.zip")
        assert requests == [url] and not timing["resources"] and not errors, (
            requests,
            timing,
            errors,
        )
        sample = dict(
            run=i + 1,
            chromium=browser.version,
            **timing,
            requests=requests,
            errors=errors,
        )
        samples.append(sample)
        print(json.dumps(sample))
        context.close()
        browser.close()
times = [sample["usable_ms"] for sample in samples]
print(
    json.dumps(
        {
            "median_ms": median(times),
            "min_ms": min(times),
            "max_ms": max(times),
            "external": 0,
        }
    )
)
