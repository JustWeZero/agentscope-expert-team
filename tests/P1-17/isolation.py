"""X03: two browsers, one public workspace, one preset and two private runs."""

import json
import os
import sys
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

TESTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(TESTS.parent), str(TESTS / "P1-13")]
from lab13 import emit, lab

from deploy.dev.first_run import background


def submit(page, api, account, marker, server):
    frames = []
    session = page.context.new_cdp_session(page)
    session.send("Network.enable")
    session.on(
        "Network.eventSourceMessageReceived",
        lambda frame: frames.append(json.loads(frame["data"])),
    )
    page.goto(api.removesuffix("api/v1/"))
    for field, value in account.items():
        page.get_by_test_id(field).fill(value)
    page.get_by_test_id("submit").click()
    expect(page.get_by_label("选择预置专家").locator("option:checked")).to_have_text(
        "简答专家"
    )
    server.parts = ("reply-", marker)
    server.delay = 0.65
    server.capture_turn = True
    page.get_by_test_id("message").fill("input-" + marker)
    with page.expect_response(api + "tasks") as pending:
        page.get_by_test_id("send").click()
    assert pending.value.ok, pending.value.status
    receipt = pending.value.json()
    expect(page.get_by_test_id("answer")).to_have_text("reply-" + marker, timeout=90000)
    assert "input-" + marker in json.dumps(server.last_messages)
    snapshot = page.request.get(api + "tasks/" + receipt["root_id"]).json()
    assert snapshot["message"] == "input-" + marker
    assert snapshot["answer"] == "reply-" + marker
    assert not snapshot["questions"] and not snapshot["history"]
    assert marker in "".join(f.get("delta") or "" for f in frames)
    assert all(f["root_id"] == receipt["root_id"] for f in frames)
    return receipt, snapshot["task"], json.dumps(server.last_messages)


def check_peer(page, api, own, other, marker, foreign):
    receipt, task, prompt = own
    opposite, their_task, _ = other
    client = page.request
    root = "tasks/" + opposite["root_id"]
    conv = "conversations/" + opposite["conversation_id"]
    headers = {"X-Requested-With": "aet-web", "Idempotency-Key": uuid4().hex}
    index = client.get(api + "conversations").json()
    assert [item["root_id"] for item in index["recent"]] == [receipt["root_id"]]
    assert marker in page.locator("body").inner_text()
    assert foreign not in page.locator("body").inner_text() + json.dumps(index) + prompt
    stream = client.get(api + "tasks/" + receipt["root_id"] + "/stream").text()
    assert "task.done" in stream and marker not in stream and foreign not in stream
    for path in (
        root,
        root + "/events",
        root + "/stream",
        "task-receipts/" + opposite["receipt_id"],
    ):
        response = client.get(api + path, timeout=5000)
        assert response.status == 404 and foreign not in response.text(), path
    assert (
        client.patch(api + conv, headers=headers, data={"title": "changed"}).status
        == 404
    )
    assert client.delete(api + conv, headers=headers).status == 404
    command = dict(
        command="submit",
        message="extra",
        version=task["version"],
        resource_id=task["resource_id"],
        conversation_id=opposite["conversation_id"],
    )
    assert client.post(api + "tasks", headers=headers, data=command).status == 404
    del command["conversation_id"]
    command["resource_id"] = their_task["resource_id"]
    denied = client.post(api + "tasks", headers=headers, data=command)
    emit(
        "other_expert",
        status=denied.status,
        code=denied.json().get("error", {}).get("code"),
    )
    assert denied.status == 404, denied.status
    page.goto(api.removesuffix("api/v1/") + "?task=" + opposite["root_id"])
    expect(page.get_by_role("alert")).to_contain_text("找不到任务")
    assert foreign not in page.locator("body").inner_text()


def inspect_objects(db, store, markers):
    rows = db.execute(
        """SELECT scope_id,task_id,manifest_key,sha256,bytes FROM checkpoint
           ORDER BY scope_id"""
    ).fetchall()
    assert [row[0] for row in rows] == [1, 2]
    keys = set()
    for scope, task, key, digest, size in rows:
        manifest = json.loads(store.get(key, digest.hex(), size))
        owner = manifest["owner"]
        assert (
            owner["org_id"],
            owner["workspace_id"],
            owner["principal_id"],
            owner["scope_id"],
            owner["task_id"],
        ) == ("1", "1", str(scope), str(scope), str(task))
        entries = manifest["entries"]
        assert "state" in entries
        for name, (file, checksum, length) in entries.items():
            assert file.startswith(f"data/v1/1/1/{scope}/") and file not in keys
            keys.add(file)
            content = store.get(file, checksum, length)
            assert markers[2 - scope].encode() not in content
            if name == "state":
                assert markers[scope - 1].encode() in content
    return len(keys)


def main():
    assert __debug__ and (Path(os.environ["AET_WEB_DIST"]) / "index.html").is_file()
    markers = [uuid4().hex, uuid4().hex]
    with (
        lab("controlled", member_copy=True) as (
            admin,
            db,
            pool,
            gateway,
            store,
            _,
            server,
            api,
            accounts,
            _,
        ),
        background(pool, db, gateway, store),
        sync_playwright() as pw,
    ):
        browser = pw.chromium.launch()
        pages = [browser.new_page(), browser.new_page()]
        runs = [
            submit(page, api, accounts[role], marker, server)
            for page, role, marker in zip(
                pages, ("owner", "member"), markers, strict=True
            )
        ]
        for i, page in enumerate(pages):
            check_peer(page, api, runs[i], runs[1 - i], markers[i], markers[1 - i])
        assert len(server.book) == 2 and all(item["authorized"] for item in server.book)
        objects = inspect_objects(admin, store, markers)
        assert admin.execute(
            "SELECT scope_id,state FROM task ORDER BY scope_id"
        ).fetchall() == [(1, "done"), (2, "done")]
        emit(
            "X03",
            roots=[r[0]["root_id"] for r in runs],
            objects=objects,
            provider_calls=len(server.book),
            browser=browser.version,
            cross_access="404",
        )
        browser.close()
    emit("PASS", case_id="X03", shutdown=True)


if __name__ == "__main__":
    main()
