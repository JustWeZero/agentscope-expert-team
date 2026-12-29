"""Run real completion delivery, revocation and a late guide across a lease takeover."""

import json
import sys
from datetime import timedelta
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "P2-06" / "server"))
from controls import BASE, action, expect, key, snapshot, submit
from lifecycle import emit, formal_space, run

from app import runner
from app.scheduler import queue


class Restart(Exception):
    """Interrupt the runner only after the final candidate and its watermark commit."""


def late_guide(browser, owner, db, gateway, store, server, expert, *, revoke=False):
    baseline = len(server.book)
    root = expect(submit(browser, expert, message="触发工具"))["root_id"]
    guide_key = uuid4().hex
    follow_key = uuid4().hex
    save = runner._save_generation
    claim = queue.claim
    posted = {}

    def short_lease(conn, holder, offer, ttl):
        return claim(conn, holder, offer, min(ttl, timedelta(seconds=9)))

    def stop_after_candidate(turn, checkpoint, prompt, state, *args):
        if state.pending:
            return save(turn, checkpoint, prompt, state, *args)
        current = snapshot(browser, root)
        for kind, path, text, token in (
            ("guide", "guides", "迟到引导用万元", guide_key),
            ("follow_up", "follow-ups", "做完继续核对去年", follow_key),
        ):
            body = {**action(current, kind), "message": text}
            receipt = expect(
                browser.post(
                    f"{BASE}/tasks/{root}/{path}", headers=key(token), json=body
                )
            )
            assert receipt["state"] == "queued"
            posted[kind] = (path, body, token, receipt["id"])
        saved, through, finishing = save(turn, checkpoint, prompt, state, *args)
        assert saved and through and not finishing
        raise Restart

    with (
        patch.object(runner, "_save_generation", stop_after_candidate),
        patch.object(queue, "claim", short_lease),
    ):
        try:
            run(db, owner, gateway, store, root, "done")
        except Restart:
            pass
        else:
            raise AssertionError("runner did not stop after the late watermark")

    assert (
        len(server.book) == baseline + 2
        and snapshot(browser, root)["state"] == "active"
    )
    task = snapshot(browser, root)["task"]["task_id"]
    deadline = monotonic() + 12
    while owner.execute(
        "SELECT due>clock_timestamp() FROM task WHERE (scope_id,task_id)=(1,%s)",
        (int(task),),
    ).fetchone()[0]:
        assert monotonic() < deadline, "old lease did not expire"
        sleep(0.05)

    for path, body, token, receipt_id in posted.values():
        assert (
            expect(
                browser.post(
                    f"{BASE}/tasks/{root}/{path}", headers=key(token), json=body
                )
            )["id"]
            == receipt_id
        )
    if revoke:
        owner.execute(
            """UPDATE native_binding SET revoked_at=clock_timestamp()
            WHERE (scope_id,resource_id,version,name)=(1,%s,%s,'calculate')""",
            (expert.resource_id, expert.version),
        )
        run(db, owner, gateway, store, root, "authorization_changed")
        assert len(server.book) == baseline + 2
        assert [row["state"] for row in snapshot(browser, root)["inputs"]] == [
            "discarded",
            "discarded",
        ]
        emit("late_guidance_revoked", extra_model_calls=0, discarded_inputs=2)
        return None
    run(db, owner, gateway, store, root, "done")
    text = [json.dumps(wire, ensure_ascii=False) for wire in server.book]
    assert len(text) == 3 and sum("迟到引导用万元" in wire for wire in text) == 1
    assert "迟到引导用万元" in text[-1] and "做完继续核对去年" not in "".join(text)
    assert "tools" not in server.book[-1]
    assert owner.execute(
        "SELECT count(*) FROM tool_call WHERE (scope_id,task_id)=(1,%s)", (int(task),)
    ).fetchone() == (1,)
    assert owner.execute(
        "SELECT used FROM execution_budget WHERE (scope_id,task_id)=(1,%s)",
        (int(task),),
    ).fetchone() == (4,)
    assert owner.execute(
        "SELECT lease_epoch FROM task WHERE (scope_id,task_id)=(1,%s)", (int(task),)
    ).fetchone() == (2,)
    current = snapshot(browser, root)
    assert [row["state"] for row in current["inputs"]] == ["applied", "applied"]
    child = current["inputs"][1]["child_root_id"]
    assert child and child != root
    run(db, owner, gateway, store, child, "done")
    assert "做完继续核对去年" in json.dumps(server.book[3], ensure_ascii=False)
    emit(
        "late_guidance",
        lease_epoch=2,
        original_tool_calls=1,
        original_model_calls=3,
        guide_deliveries=1,
        follow_up_roots=1,
        spent_steps=4,
    )
    return current["conversation_id"], current["instance_id"]


def compress_with_input(
    browser, owner, db, gateway, store, server, expert, conversation, instance
):
    root = expect(
        submit(
            browser,
            expert,
            conversation=conversation,
            instance={"mode": "reuse", "id": instance},
            message="触发工具 再核对",
        )
    )["root_id"]
    begin = len(server.book)
    request = gateway._request
    queued = []

    async def size(_broker, _route, _expert, prompt, _limit):
        return 6100 if prompt.history and prompt.exchanges else 256

    async def during_compression(route, expert, prompt, *args):
        if prompt.compact and not queued:
            before = snapshot(browser, root)
            for command, path, text in (
                ("guide", "guides", "压缩期间继续用万元"),
                ("follow_up", "follow-ups", "做完再查本季"),
            ):
                url = f"{BASE}/tasks/{root}/{path}"
                payload = {**action(before, command), "message": text}
                headers = key()
                receipt = expect(browser.post(url, json=payload, headers=headers))
                assert receipt["state"] == "queued"
                assert (
                    expect(browser.post(url, json=payload, headers=headers)) == receipt
                )
                queued.append((url, payload, headers, receipt["id"]))
        return await request(route, expert, prompt, *args)

    with (
        patch.object(runner, "prompt_size", size),
        patch.object(gateway, "_request", during_compression),
    ):
        run(db, owner, gateway, store, root, "done")
    wires = [json.dumps(model, ensure_ascii=False) for model in server.book[begin:]]
    assert len(wires) == 3 and "压缩期间继续用万元" in wires[-1]
    assert sum("压缩期间继续用万元" in wire for wire in wires) == 1
    assert all("做完再查本季" not in wire for wire in wires)
    for url, payload, headers, input_id in queued:
        replay = expect(browser.post(url, json=payload, headers=headers))
        assert replay["state"] == "applied" and replay["id"] == input_id
    after = snapshot(browser, root)
    task = int(after["task"]["task_id"])
    purposes = owner.execute(
        "SELECT purpose FROM model_call WHERE (scope_id,task_id)=(1,%s) ORDER BY request_no",
        (task,),
    ).fetchall()
    assert purposes == [("initial",), ("summary",), ("continuation",)]
    child = after["inputs"][1]["child_root_id"]
    run(db, owner, gateway, store, child, "done")
    assert "做完再查本季" in json.dumps(server.book[-1], ensure_ascii=False)
    emit(
        "compression",
        model_purposes=[row[0] for row in purposes],
        guide_model_requests=1,
        follow_up_roots=1,
    )


def deliveries(browser, owner, db, gateway, store, server, expert, recipient_expert):
    source_one, source_two = [
        expect(submit(browser, expert, message=text))["root_id"]
        for text in ("完成甲", "完成乙")
    ]
    follower, reader = [
        expect(submit(browser, recipient_expert))["root_id"] for _ in range(2)
    ]

    def subscribe(source, dest, mode):
        expect(
            browser.put(
                f"{BASE}/tasks/{source}/message-subscriptions",
                json={"recipient_root_id": dest, "mode": mode},
            )
        )

    subscribe(source_one, follower, "passive")
    subscribe(source_two, follower, "follow")
    subscribe(source_one, reader, "passive")
    run(db, owner, gateway, store, source_one, "done")
    run(db, owner, gateway, store, source_two, "done")

    def inbox(root):
        return expect(browser.get(f"{BASE}/task-messages", params={"root_id": root}))[
            "items"
        ]

    received = inbox(follower)
    assert len(received) == 2 and all(
        item["kind"] == "result" and item["message"] is None for item in received
    )
    first, second = received
    assert not first["follow_up_id"] and second["follow_up_id"]
    ref = first["result_ref"]
    artifact = (
        f"{BASE}/tasks/{ref['root_id']}/results/{ref['ref']}/{ref['version']}/content"
    )
    assert browser.get(artifact).text == "受控任务完成。"
    before = inbox(reader)[0]
    assert expect(browser.post(f"{BASE}/task-messages/{before['id']}/read", json={}))[
        "read_at"
    ]
    subscribe(source_one, reader, "follow")
    assert not inbox(reader)[0]["follow_up_id"]

    subscribe(source_one, follower, "follow")
    subscribe(source_one, follower, "follow")
    assert {item["follow_up_id"] for item in inbox(follower)} == {
        second["follow_up_id"]
    }
    expect(browser.post(f"{BASE}/task-messages/{first['id']}/read", json={}))
    assert owner.execute("SELECT count(*) FROM task_message_follow_up").fetchone() == (
        1,
    )
    owner.execute(
        "UPDATE resource_version SET revoked_at=clock_timestamp() WHERE (scope_id,resource_id,version)=(1,%s,%s)",
        (expert.resource_id, expert.version),
    )
    assert inbox(follower) == [] and inbox(reader) == []
    assert browser.get(artifact).status_code == 404
    expect(
        browser.post(f"{BASE}/task-messages/{first['id']}/read", json={}),
        404,
        "not_found",
    )
    assert snapshot(browser, follower)["state"] == "active"
    emit(
        "delivery",
        completion_refs=3,
        follow_up_batches=1,
        read_then_follow_never_woke=True,
        revoked_reference_denied=True,
    )


def main():
    with formal_space() as (
        browser,
        owner,
        db,
        gateway,
        store,
        server,
        expert,
        first,
        second,
    ):
        conversation, instance = late_guide(
            browser, owner, db, gateway, store, server, expert
        )
        compress_with_input(
            browser, owner, db, gateway, store, server, expert, conversation, instance
        )
        late_guide(browser, owner, db, gateway, store, server, expert, revoke=True)
        deliveries(browser, owner, db, gateway, store, server, first, second)
    emit("summary", status="PASS")


if __name__ == "__main__":
    main()
