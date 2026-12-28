"""X32 and PI-09 in a disposable PostgreSQL, object store and loopback HTTP model."""

import json
import sys
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "P2-06/server"))
import lifecycle as rig
from controls import API, BASE, SCOPE, expect, key, snapshot, submit

from app.context import background, history
from app.sandbox import Handle
from app.storage import scoped
from app.tools import work_files


def model(self):
    assert self.authorized()
    server = self.server
    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
    messages = body["messages"]
    summary = "仅生成一份简洁" in messages[0]["content"]
    results = [m for m in messages if m["role"] == "tool"]
    large = (
        server.scenario == "files"
        and results
        and len([m for m in messages if m["role"] == "user"]) > 1
    )
    self.send_response(200)
    if self.path == "/tokenize":
        tokens = 6000 if large else server.tokens
        if summary:
            tokens = 500
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.send({"count": tokens, "max_model_len": 8192}, document=True)
        return
    self.send_header("Content-Type", "text/event-stream")
    self.end_headers()
    server.book.append(messages)
    server.model = body["model"]
    call = None
    if server.scenario == "files" and not summary and len(results) < 2:
        call = {
            "name": "file_read",
            "call_id": "read_" + uuid4().hex,
            "arguments": json.dumps(
                server.pin | {"start": len(results) + 1, "lines": 1}
            ),
        }
    text = "前次摘要" if summary else "确认入库"
    self.chat("gen_" + uuid4().hex, text, call, body["stream"])


def search(client, text):
    return expect(client.post(BASE + "/search", json={"text": text}))["items"]


def wait_generation(owner, generation):
    end = monotonic() + 10
    while monotonic() < end:
        row = owner.execute(
            "SELECT through_root,body FROM instance_digest WHERE generation=%s",
            (generation,),
        ).fetchone()
        if row:
            return row
        sleep(0.05)
    raise AssertionError("missing background summary")


def exercise(user, owner, db, gateway, store, server, expert):
    def send(text, cid=None, *, target=expert, materials=None, run=True):
        data = expect(
            submit(user, target, conversation=cid, message=text, target_extra=materials)
        )
        if run:
            rig.run(db, owner, gateway, store, data["root_id"], "done")
        return data

    server.tokens = 256
    original = "核对甲仓" + "甲" * 1200 + "批号 888"
    first = send(original)
    cid = first["conversation_id"]
    instance = int(snapshot(user, first["root_id"])["instance_id"])
    start, release = Event(), Event()
    extract = background.extract

    def hold(source, limit):
        start.set()
        assert release.wait(timeout=30)
        return extract(source, limit)

    def source(root):
        with scoped(db, SCOPE):
            return history.read(
                db, 1, instance, expert.resource_id, expert.version, int(root)
            )

    server.tokens = 3400
    correction = "更正为 12 月 3 日"
    with patch.object(background, "extract", hold):
        try:
            second = send(correction, cid)
            assert start.is_set() and not release.is_set()
            assert (
                snapshot(user, second["root_id"])["history"][0]["message"] == original
            )
            stale = source(second["root_id"])
            assert stale.generation == 0
        finally:
            release.set()
        end, body = wait_generation(owner, 1)
    assert (
        end == int(first["root_id"]) and "批号 888" in body and correction not in body
    )
    with scoped(db, SCOPE):
        assert not history.publish(db, stale, end, "过期版本")
    assert search(user, "批号 888")[0]["root_id"] == first["root_id"]
    server.tokens = 5200
    third = send("按新日期处理", cid)
    assert any(correction == part["content"] for part in server.book[-1])
    assert any(body in part["content"] for part in server.book[-1])
    through, urgent = wait_generation(owner, 2)
    assert through == int(second["root_id"]) and correction in urgent
    assert not owner.execute(
        "SELECT 1 FROM model_call WHERE purpose='summary'"
    ).fetchone()
    rig.emit(
        "append",
        held_while_answer_committed=True,
        generation=2,
        previous_kept=True,
        correction_full=True,
        sync_below_70=0,
        stale_version=False,
    )

    pending = send("压缩失败时保留全文", cid, run=False)
    previous = source(pending["root_id"])
    assert [r[0] for r in previous.delta] == [int(third["root_id"])]
    with owner.transaction():
        owner.execute("ALTER TABLE revision DISABLE TRIGGER fixed")
        owner.execute("UPDATE revision SET message='已改写' WHERE root_id=%s", (end,))
        owner.execute("ALTER TABLE revision ENABLE TRIGGER fixed")
    with scoped(db, SCOPE):
        assert not history.publish(db, previous, int(third["root_id"]), "旧原文")
    fresh = source(pending["root_id"])
    assert not fresh.summary and fresh.delta[0][2] == "已改写"
    failed = Event()

    def fault(*_):
        failed.set()
        raise ValueError("synthetic failure")

    with patch.object(background, "extract", fault):
        rig.run(db, owner, gateway, store, pending["root_id"], "done")
        assert failed.wait(timeout=5)
    assert len(search(user, "已改写")) == 1 and search(user, "批号 888") == []
    assert owner.execute("SELECT count(*) FROM instance_digest").fetchone() == (2,)
    rig.emit(
        "stale_source",
        changed_message=True,
        invalid_summary_reused=False,
        failure_preserved=True,
    )

    with API["client"]() as other:
        expect(
            other.post(BASE + "/auth/register", json=API["credentials"]("outsider")),
            201,
        )
        assert not search(other, "确认入库")
        assert other.get(BASE + "/tasks/" + first["root_id"]).status_code == 404
    assert len(search(user, "确认入库")) == 4
    assert not search(user, "%")
    assert user.post(BASE + "/search", json={"text": " "}).status_code == 422
    assert (
        user.post(BASE + "/search", json={"text": "确认", "scope": 2}).status_code
        == 422
    )
    assert user.delete(BASE + "/conversations/" + cid).status_code == 204
    with scoped(db, SCOPE):
        assert not history.publish(db, fresh, int(third["root_id"]), "迟到")
    assert not owner.execute("SELECT 1 FROM instance_digest").fetchone()
    assert not search(user, "确认入库")
    rig.emit("erase", cross_member_hits=0, late_write=False, remaining_digests=0)

    server.tokens = 256
    route = next(iter(gateway.broker._routes.values()))[0]
    reader = rig.publish(
        owner,
        SCOPE,
        gateway.broker,
        route,
        name="分段读取",
        native_tools=["file_read"],
        context_limit=8192,
    )
    first = send("核对此前的台账", target=reader)
    material = "内部回执甲" + "A" * 2800 + "\n内部回执乙" + "B" * 2800 + "\n"
    attachment = rig.attach(user, reader, material)
    last = send(
        "最新更正为 12 月 4 日，尚待乙仓确认",
        first["conversation_id"],
        target=reader,
        materials=attachment,
        run=False,
    )
    fid, edition, digest = owner.execute(
        "SELECT file_id,version,digest FROM work_version WHERE root_id=%s",
        (int(last["root_id"]),),
    ).fetchone()
    server.pin = {"path": f"managed/{fid}/v{edition}", "sha256": digest.hex()}
    server.scenario = "files"
    dispatch = work_files.dispatch

    def with_handle(turn, scope, snapshot, pool, handle, action, args):
        handle = Handle(
            owner=snapshot.owner,
            holder=turn.holder,
            epoch=str(turn.epoch),
            allocation=uuid4(),
        ).model_dump(mode="json")
        return dispatch(turn, scope, snapshot, pool, handle, action, args)

    start = len(server.book)
    with patch.object(work_files, "dispatch", with_handle):
        rig.run(db, owner, gateway, store, last["root_id"], "done")
    first_call, summary, continuation, final = server.book[start:]
    assert "核对此前的台账" in str(first_call)
    assert "仅生成一份简洁" in summary[0]["content"] and "内部回执" not in str(summary)
    assert "前次摘要" in str(continuation) and "尚待乙仓确认" in str(final)
    calls = [m["tool_calls"][0]["id"] for m in final if m.get("tool_calls")]
    results = [m for m in final if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == calls and len(calls) == 2
    assert all(digest.hex() in r["content"] for r in results)
    assert [json.loads(r["content"])["start"] for r in results] == [1, 2]
    assert len(search(user, "确认入库")) == 2
    for value in ("内部回执", digest.hex(), "managed/", calls[0], "前次摘要"):
        assert not search(user, value)
    assert owner.execute("SELECT count(*) FROM work_access").fetchone() == (2,)
    assert owner.execute(
        "SELECT count(*) FROM model_call WHERE purpose='summary'"
    ).fetchone() == (1,)
    rig.emit(
        "file_segments",
        bytes=len(material.encode()),
        version=edition,
        paired_reads=len(calls),
        model_requests=len(server.book) - start,
        summary_before_continuation=True,
        internal_hits=0,
        sync_above_70=1,
    )
    server.scenario = "ok"
    draft = API["create"](
        user,
        {
            "name": "禁止搜索的草稿",
            "kind": "native",
            "instructions": "草稿隐私",
            "model": {
                "origin": "preset",
                "id": str(reader.model_id),
                "version": reader.model_version,
            },
        },
    )
    trial = "试跑隐私"
    plan = expect(
        user.post(
            BASE + "/trials/plan",
            json={
                "agent_id": draft,
                "revision": 1,
                "mode": "simulate",
                "message": trial,
            },
        ),
        201,
    )
    hidden = expect(
        user.post(
            BASE + "/trials",
            json={
                "plan_id": plan["plan_id"],
                "message": trial,
            },
            headers=key(),
        ),
        201,
    )
    rig.run(db, owner, gateway, store, hidden["root_id"], "done")
    assert not search(user, trial) and not search(user, "草稿隐私")
    assert len(search(user, "确认入库")) == 2
    owner.execute("UPDATE membership SET enabled=false WHERE scope_id=1")
    status = user.post(
        BASE + "/search",
        json={"text": "确认入库"},
        headers={"X-Workspace-Id": "1", "X-Expected-Principal-Id": "1"},
    ).status_code
    assert status in (401, 403), status
    assert not search(user, "确认入库")
    rig.emit("isolation", draft_hits=0, trial_hits=0, revoked_status=status)


if __name__ == "__main__":
    with rig.formal_space() as args, patch.object(rig.Handler, "reply", model):
        exercise(*args[:6], args[7])
    rig.emit("summary", status="PASS")
