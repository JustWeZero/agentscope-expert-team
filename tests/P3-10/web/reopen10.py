"""X28-01. Keep the old version through a file edit, explicit reuse and a second delivery."""

import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "tests/P3-07"), str(ROOT / "tests/P3-10/inherit")]
from browser07 import api, button, sign_in
from scenario07 import emit, members, request, rows, write
from scenario10 import EXTRA, MESSAGE, NAME, TEXT, complete, partial

OUT = ROOT / ".runtime/P3-10/web"


def open_source(page, card, item, shot=None):
    source = card.locator('[data-ref="' + item["ref"] + '"]')
    expect(source).to_contain_text("第 " + str(item["version"]) + " 版")
    with page.expect_response("**/tasks/" + item["root_id"] + "/results") as read:
        button(source, "查看所引成果").click()
    assert read.value.status == 200
    dialog = page.get_by_role("dialog", name="成果与来源")
    expect(dialog).to_contain_text("事件 #" + item["ref"])
    expect(dialog).to_contain_text("任务 #" + item["task_id"])
    expect(dialog.get_by_role("combobox")).to_have_count(0)
    if item["key"] == "乙":
        expect(dialog).to_contain_text("乙仓.txt")
        with page.expect_download() as download:
            dialog.get_by_role("button", name=NAME).click()
        assert download.value.path().read_text(encoding="utf-8") == TEXT
    if shot:
        dialog.screenshot(path=OUT / (shot + ".png"))
    button(dialog, "关闭成果").click()


def reopen(page, state, view):
    root = view["root_id"]
    pin = view["final_result_ref"]
    card = page.locator('[data-testid=delivery][data-root="' + root + '"]')
    expect(card).to_contain_text("部分完成")
    expect(card).to_contain_text(NAME)
    expect(card).to_contain_text("下一步")
    expect(page.get_by_test_id("stats")).to_have_count(0)
    expect(button(page, "安全重试")).to_have_count(0)
    card.screenshot(path=OUT / "partial.png")
    open_source(page, card, pin, "version")
    page.set_viewport_size({"width": 390, "height": 844})
    assert card.evaluate("el=>el.scrollWidth <= el.clientWidth")
    button(page, "补件另开").click()
    modal = page.get_by_role("dialog", name="选择已有成果")
    expect(modal.locator(".source")).to_have_count(1)
    modal.get_by_role("checkbox", name="成果 #" + pin["ref"]).check()
    modal.get_by_role("checkbox", name=NAME).check()
    expect(modal).to_contain_text("1 份成果 · 1 份文件")
    modal.screenshot(path=OUT / "select.png")
    button(modal, "添加到新目标").click()
    expect(page.get_by_test_id("message")).to_be_focused()
    page.set_viewport_size({"width": 1280, "height": 1000})
    page.get_by_label("选择附件").set_input_files(
        {"name": "甲仓补件.txt", "mimeType": "text/plain", "buffer": EXTRA.encode()}
    )
    expect(page.get_by_role("list", name="待发送附件")).to_contain_text("第 1 版")
    page.get_by_test_id("message").fill(EXTRA)
    start = perf_counter()
    with page.expect_response("**/tasks/" + root + "/reopen") as result:
        page.get_by_test_id("send").click()
        button(page, "确认发送").click()
    assert result.value.status == 200, (
        result.value.status,
        result.value.json().get("error"),
    )
    receipt = result.value.json()
    body = result.value.request.post_data_json
    key = {"Idempotency-Key": result.value.request.headers["idempotency-key"]}
    path = "tasks/" + root + "/reopen"
    expect(page.get_by_test_id("question").locator("p")).to_have_text(EXTRA)
    elapsed = round(1000 * (perf_counter() - start), 2)
    assert write(state.user, path, body, key=key) == receipt
    new = receipt["root_id"]
    assert new != root and receipt["conversation_id"] == view["conversation_id"]
    (selected,) = body["sources"]
    assert (
        selected["artifact_id"] == pin["ref"] and selected["version"] == pin["version"]
    )
    assert selected["files"] == [
        {k: pin["files"][0][k] for k in ("file_id", "version")}
    ]
    assert len(body["attachments"]) == 1 and len(rows(state, new)) == 1
    assert state.admin.execute(
        "SELECT count(*) FROM goal_origin WHERE source_root_id=%s", (int(root),)
    ).fetchone() == (1,)
    emit(
        "reopen",
        ms=elapsed,
        source_file_version=1,
        latest_version=2,
        new_attachments=1,
        replays=1,
        new_roots=1,
    )
    return new


def exercise(state):
    root = partial(state)
    view = request(state.user, "tasks/" + root)
    assert view["partial"] and not view["failed"] and not view["answer"]
    (pin,) = view["sources"]
    assert pin == view["final_result_ref"] and pin["key"] == "乙"
    (file,) = pin["files"]
    assert file["version"] == 1
    edited = write(
        state.user,
        f"files/{root}/" + file["file_id"],
        {"expected_version": 1, "text": "后续独立编辑，不属于原件"},
    )
    assert edited["version"] == 2
    with (
        sync_playwright() as pw,
        api() as (url, _),
        pw.chromium.launch() as browser,
        ThreadPoolExecutor(1) as pool,
    ):
        page = sign_in(browser, url, state.accounts["member"])
        page.goto(url + "/?task=" + root)
        new = reopen(page, state, view)
        pool.submit(complete, state, new).result()
        expect(page.get_by_test_id("answer")).to_have_text(MESSAGE, timeout=15000)
        done = request(state.user, "tasks/" + new)
        assert (
            done["state"] == "done"
            and not done["failed"]
            and not done["partial"]
            and not done["unmet_requirements"]
        )
        card = page.locator('[data-testid=delivery][data-root="' + new + '"]')
        expect(card).to_contain_text(NAME)
        expect(page.get_by_test_id("stats")).to_have_count(1)
        expect(page.get_by_test_id("history")).to_contain_text("部分完成")
        card.screenshot(path=OUT / "complete.png")
        assert {item["key"] for item in done["sources"]} == {"甲", "乙"}
        for source in done["sources"]:
            open_source(page, card, source)
        open_source(page, card, done["final_result_ref"])
        old = request(state.user, "tasks/" + root)
        assert old["state"] == "partial" and old["sources"] == [pin]
        assert len(rows(state, new)) == 2
        emit(
            "complete",
            sources=2,
            final_opened=True,
            old_state="partial",
            new_children=1,
            old_file_text_preserved=True,
        )


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    with members() as state:
        exercise(state)
    emit("summary", status="PASS")
