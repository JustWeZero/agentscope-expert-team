"""X20-01. Keep a competing edit and publish a manually merged file."""

import sys
from pathlib import Path
from time import perf_counter

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "P2-05/web"))
from dialogue import (
    button,
    credentials,
    environment,
    lab,
    prepare,
    response,
    send,
    sign_in,
)

lab.OUT = HERE / ".runtime"
NAME = "经营月报.txt"
BODY = "2026 年 12 月\n营业收入 170 万元"
APPENDIX = "附表\n铁路 120 万元\n公路 50 万元"


def open_files(page):
    button(page, "工作文件").click()
    dialog = page.get_by_role("dialog", name="工作文件")
    expect(dialog).to_be_visible()
    expect(button(dialog, "新建文件")).to_be_enabled()
    return dialog


def create(dialog, name, text):
    button(dialog, "新建文件").click()
    dialog.get_by_label("文件名", exact=True).fill(name)
    dialog.get_by_label("文件内容").fill(text)
    button(dialog, "发布版本").click()
    expect(dialog.get_by_role("status")).to_contain_text("已发布第 1 版")
    expect(dialog.get_by_label("文件预览")).to_be_visible()


def downloaded(page, dialog):
    with page.expect_download() as result:
        button(dialog, "下载").click()
    return result.value.suggested_filename, result.value.path().read_text("utf8")


def run(name):
    out = lab.OUT / name
    out.mkdir(parents=True)
    with (
        environment(name) as (url, db, key, emit),
        lab.client(url) as owner,
        sync_playwright() as pw,
        pw.chromium.launch() as browser,
    ):
        member = credentials("member")
        prepare(db, owner, url, key, credentials("staff"), member)
        page = sign_in(browser, url, member)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        receipt, _ = send(page, "chat", "汇总本月经营数据")
        root = receipt["root_id"]
        dialog = open_files(page)
        create(dialog, NAME, "2026 年 12 月")
        button(dialog, "编辑").click()
        dialog.get_by_label("基于第 1 版编辑").fill(APPENDIX)
        tab = browser.new_page(storage_state=page.context.storage_state())
        tab.on("pageerror", lambda e: errors.append(str(e)))
        tab.goto(page.url)
        expect(tab.get_by_test_id("dialogue")).to_have_attribute("data-state", "cancelled")
        other = open_files(tab)
        other.get_by_role("button", name=NAME).click()
        button(other, "编辑").click()
        other.get_by_label("基于第 1 版编辑").fill(BODY)
        button(other, "发布版本").click()
        expect(other.get_by_role("status")).to_contain_text("已发布第 2 版")
        with page.expect_response(
            lambda r: r.request.method == "POST" and "/files/" in r.url
        ) as sent:
            button(dialog, "发布版本").click()
        assert sent.value.status == 409, sent.value.status
        expect(dialog.get_by_label("文件预览")).to_have_text(APPENDIX)
        expect(dialog.get_by_role("status")).to_contain_text("修改已保存为第 3 版")
        button(dialog, "与最新版合并").click()
        expect(dialog.get_by_label("待合入的第 3 版")).to_have_value(APPENDIX)
        editor = dialog.get_by_label("基于第 2 版编辑")
        expect(editor).to_have_value(BODY)
        final = BODY + "\n" + APPENDIX
        editor.fill(final)
        dialog.screenshot(path=out / "merge.png")
        button(dialog, "合入并发布").click()
        expect(dialog.get_by_role("status")).to_contain_text("已发布第 4 版")
        expect(dialog.get_by_label("文件预览")).to_have_text(final)
        assert downloaded(page, dialog) == (NAME, final)
        dialog.get_by_label("版本历史").select_option("3")
        expect(dialog.get_by_label("文件预览")).to_have_text(APPENDIX)
        expect(
            dialog.get_by_label("版本历史").locator("option:checked")
        ).to_contain_text("已合入第 4 版")
        dialog.get_by_label("版本历史").select_option("4")
        page.once("dialog", lambda d: d.accept())
        button(dialog, "删除文件").click()
        expect(dialog.get_by_role("status")).to_contain_text("仍可读取")
        assert downloaded(page, dialog) == (NAME, final)
        emit(
            "merge",
            root=root,
            published=[1, 2, 4],
            preserved=3,
            old_version_readable=True,
        )
        button(dialog, "返回").click()
        huge = "数据" * 500000
        with response(page, "GET", "/1/preview") as preview:
            start = perf_counter()
            create(dialog, "大文件.txt", huge)
        elapsed = round(1000 * (perf_counter() - start), 1)
        r = preview.value
        text = r.body().decode("utf-8")
        assert r.headers["x-truncated"] == "true" and 65532 <= len(r.body()) <= 65536
        assert huge.startswith(text)
        expect(dialog.get_by_text("仅预览前", exact=False)).to_be_visible()
        assert downloaded(page, dialog) == ("大文件.txt", huge)
        dialog.screenshot(path=out / "preview.png")
        emit(
            "preview", chars=len(huge), bytes=len(r.body()), create_and_open_ms=elapsed
        )
        button(dialog, "返回").click()
        button(dialog, "全部任务").click()
        expect(dialog.get_by_role("button", name=NAME)).to_be_visible()
        page.set_viewport_size({"width": 390, "height": 820})
        assert dialog.evaluate("(el)=>el.scrollWidth<=el.clientWidth+1")
        search = dialog.get_by_label("搜索文件名").bounding_box()
        first = dialog.locator(".entries button").first.bounding_box()
        assert search["y"] + search["height"] <= first["y"]
        dialog.screenshot(path=out / "history.png")
        assert not errors, errors
        assert db.execute("SELECT count(*) FROM model_call").fetchone() == (0,)


if __name__ == "__main__":
    run(sys.argv[1])
