"""Check the current and previous answers with a local task and a private clipboard."""

import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from replay_forms import HOME, intercept

JOB = "411d9b88-94f7-41c2-807e-07786f843aa2"
TABLE = "| 日期 | 数量 |\n| --- | ---: |\n| 周一 | 3 |\n| 周二 | 4 |"
ANSWER = f"""{TABLE}
| 周三 | 2 |

合计 **9 张**。

- 已上报
- *已复核*

详见 [引用](https://example.org/data)，作业 {JOB}（版本 2）。
旧版 {JOB}（版本 1）。再次查看 `{JOB}`。

`<script>bad()</script>`

```html
<img src=x>
```

<img src="https://example.org/pixel" onerror="bad()">
![远程图片](https://example.org/pixel)
[不可用](javascript:bad)
[文件](file:///tmp/answer)

| 一 | 二 | 三 | 四 | 五 | 六 | 七 | 八 | 九 |
|---|---|---|---|---|---|---|---|---|
| 数据 | 数据 | 数据 | 数据 | 数据 | 数据 | 数据 | 数据 | 数据 |
"""


def check(page, build):
    responses = intercept(page, build)
    responses["tasks/4"] = {
        "root_id": "4", "conversation_id": "9", "cursor": "5", "state": "done",
        "task": {"task_id": "4", "state": "done", "resource_id": "8", "version": 1},
        "history": [{"root_id": "2", "state": "done", "message": "前两日", "answer": TABLE}],
        "answer": ANSWER, "message": "补报周三", "allowed_actions": [], "activity": [],
    }
    responses["jobs"] = {"jobs": [{
        "job_id": JOB, "root_id": "4", "state": "succeeded", "operation_id": "17", "result_version": 2,
    }]}
    responses["jobs/receipts"] = {"receipts": []}
    page.add_init_script("""Object.defineProperty(navigator, 'clipboard', {value: {
        writeText: async text => { window.copied = text }
    }})""")
    remote = []
    page.on("request", lambda r: remote.append(r.url) if not r.url.startswith(HOME) else None)
    page.goto(HOME + "?task=4&view=task")
    answer = page.get_by_test_id("answer")
    expect(answer).to_have_count(1)
    expect(answer.locator("strong")).to_have_text("9 张")
    expect(answer.locator("table").first.locator("td")).to_have_text(["周一", "3", "周二", "4", "周三", "2"])
    expect(page.get_by_test_id("history").locator(".answer th")).to_have_text(["日期", "数量"])
    expect(answer.locator("li em")).to_have_text("已复核")
    expect(answer.locator("pre code")).to_have_text("<img src=x>")
    expect(answer.locator("script, img, iframe")).to_have_count(0)
    expect(answer.locator("a")).to_have_attribute("href", "https://example.org/data")
    expect(answer).to_contain_text(f"旧版 {JOB}（版本 1）")
    links = answer.get_by_role("button", name="操作 17")
    expect(links).to_have_count(2)
    links.first.click()
    expect(page.locator("#job-" + JOB)).to_be_focused()
    for width in (1280, 390):
        page.set_viewport_size({"width": width, "height": 844})
        assert answer.evaluate("a => a.scrollWidth <= a.clientWidth")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.get_by_role("button", name="复制纯文本").last.click()
    copied = page.evaluate("window.copied")
    assert "合计 9 张" in copied and "**" not in copied and "---" not in copied
    page.get_by_role("button", name="复制原文").last.click()
    assert page.evaluate("window.copied") == ANSWER
    page.get_by_test_id("history").get_by_role("button", name="复制原文").click()
    assert page.evaluate("window.copied") == TABLE
    page.evaluate("() => { navigator.clipboard.writeText = () => Promise.reject(new Error()) }")
    page.get_by_role("button", name="复制原文").last.click()
    expect(page.get_by_label("待复制内容")).to_have_value(ANSWER)
    assert not remote, remote


if __name__ == "__main__":
    build = Path(sys.argv[1] if len(sys.argv) > 1 else "web/dist").resolve()
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(reduced_motion="reduce")
        errors = []
        page.on("pageerror", errors.append)
        check(page, build)
        assert not errors, errors
        print("Answer rendering, copy, job references and width passed.")
