"""Use a live PostgreSQL queue, object store and loopback model with sealed sources."""

import json
import runpy
from time import perf_counter
from unittest.mock import patch

from boundaries import BASE, TESTS, expect, key, seed, snapshot, submit
from lifecycle import API, attach, formal_space, run

from app.gateway import Turn

previous = runpy.run_path(str(TESTS / "P1-23/server/fixtures.py"))


def partial(turn, state, *, root_state=None):
    # Stand in only for P3-10's terminal classification. The answer and
    # native calculation are still sealed by the real runner and its lease.
    assert state == "done" and root_state is None
    turn.db.execute(
        """UPDATE task SET state='done',holder=NULL,claimed_at=NULL,due=NULL
                     WHERE scope_id=%s AND task_id=%s AND attempt_no=%s""",
        turn.key,
    )
    turn.db.execute(
        "UPDATE root_task SET state='partial' WHERE root_id=%s",
        (int(turn.msg.root_id),),
    )


def chosen(user, expert, first, *, extra=None):
    original = first["root_id"]
    source = expect(user.get(f"{BASE}/tasks/{original}/goal"))
    assert source["can_reopen"]
    item = source["items"][-1]
    ref = {k: item[k] for k in ("artifact_id", "version", "task_id", "attempt_no")}
    ref["files"] = [
        {"file_id": f["file_id"], "version": f["version"]} for f in item["files"]
    ]
    data = {
        "resource_id": str(expert.resource_id),
        "version": expert.version,
        "conversation_id": first["conversation_id"],
        **(extra or {}),
    }
    pins = dict(source_root_id=original, source_revision_no=1, sources=[ref])
    approval = expect(
        user.post(
            f"{BASE}/chat/preview",
            json=data | {"mode": "chat", "instance": {"mode": "new"}, "source": pins},
        )
    )
    return data | pins | {
        "command": "reopen",
        "message": "补充核对",
        "fingerprint": approval["fingerprint"],
    }


def main():
    with formal_space() as (user, owner, db, gateway, store, server, worker, expert, _):
        waiting = expect(submit(user, expert, message="先等我的材料"))
        original = waiting["root_id"]
        previous["seed"](owner, original)
        first = expect(
            submit(
                user,
                expert,
                conversation=waiting["conversation_id"],
                target_extra=attach(user, expert, "乙方固定明细"),
                message="仅处理乙方",
            )
        )
        source = first["root_id"]
        run(db, owner, gateway, store, source, "done")
        assert snapshot(user, original)["state"] == "waiting"
        path = f"{BASE}/tasks/{source}/reopen"
        body = chosen(user, expert, first, extra=attach(user, expert, "甲方新材料"))
        pin = body["sources"][0]
        old = pin["files"][0]["file_id"]
        headers = key()
        before = perf_counter()
        receipt = expect(user.post(path, json=body, headers=headers))
        elapsed = round((perf_counter() - before) * 1000)
        assert receipt == expect(user.post(path, json=body, headers=headers))
        assert receipt == expect(
            user.get(f"{BASE}/task-receipts?command=reopen", headers=headers)
        )
        new = receipt["root_id"]
        assert new != source and receipt["conversation_id"] == first["conversation_id"]
        assert (
            snapshot(user, new)["instance_id"] != snapshot(user, source)["instance_id"]
        )
        wrong = body | {"sources": [pin | {"version": 2}]}
        expect(
            user.post(path, json=wrong, headers=headers), 409, "idempotency_conflict"
        )
        expect(user.post(path, json=wrong, headers=key()), 409, "source_changed")
        wrong_file = body | {
            "sources": [pin | {"files": [{"file_id": old, "version": 2}]}]
        }
        expect(user.post(path, json=wrong_file, headers=key()), 409, "source_changed")
        expect(
            user.post(path, json=body | {"conversation_id": "999999"}, headers=key()),
            409,
            "source_changed",
        )
        with API["client"]() as outsider:
            expect(
                outsider.post(
                    f"{BASE}/auth/register", json=API["credentials"]("outsider")
                ),
                201,
            )
            expect(outsider.post(path, json=body, headers=key()), 404, "not_found")
            preview = {k: body[k] for k in ("resource_id", "version", "conversation_id")}
            pins = {k: body[k] for k in ("source_root_id", "source_revision_no", "sources")}
            expect(
                outsider.post(
                    f"{BASE}/chat/preview",
                    json=preview | {"mode": "chat", "instance": {"mode": "new"}, "source": pins},
                ),
                404,
                "not_found",
            )
        assert owner.execute("SELECT count(*) FROM root_task").fetchone()[0] == 3
        assert user.get(f"{BASE}/files/{new}/{old}/1/preview").status_code == 404
        file_path = f"{BASE}/files/{source}/{old}"
        assert user.delete(file_path + "?expected_version=1").status_code == 204
        assert user.get(file_path + "/1/preview").text == "乙方固定明细"
        run(db, owner, gateway, store, new, "done")
        text = json.dumps(server.book[-1], ensure_ascii=False)
        assert all(x in text for x in ["乙方固定明细", "甲方新材料", "受控任务完成。"])
        assert "先等我的材料" not in text and "仅处理乙方" not in text
        assert len(expect(user.get(f"{BASE}/tasks/{new}/goal"))["inputs"]) == 2
        print(
            json.dumps(
                {
                    "case": "sealed",
                    "source_calls": 1,
                    "other_waiting": True,
                    "accepted_ms": elapsed,
                    "new_inputs": 2,
                    "replay_same_root": True,
                    "wrong_versions": 409,
                    "cross_root": 404,
                }
            ),
            flush=True,
        )
        ended = expect(submit(user, worker, message="触发工具"))
        rid = ended["root_id"]
        nodes = seed(owner, rid, (expert.resource_id, expert.version))
        previous["pending"](owner, rid, task_id=nodes["left"])
        owner.execute(
            "UPDATE task SET state='cancelled',holder=NULL,claimed_at=NULL,due=NULL WHERE root_id=%s AND task_id<>%s",
            (rid, nodes["top"]),
        )
        with patch.object(Turn, "close", partial):
            run(db, owner, gateway, store, rid, "done")
        request = chosen(user, worker, ended)
        target = f"{BASE}/tasks/{rid}/reopen"
        accepted = expect(user.post(target, json=request, headers=key()))["root_id"]
        assert snapshot(user, rid)["state"] == "partial"
        assert expect(user.get(f"{BASE}/tasks/{accepted}/goal"))["pending"] == 1
        import psycopg

        try:
            previous["pending"](owner, accepted)
        except psycopg.errors.CheckViolation as exc:
            assert "verify previous operation" in str(exc), exc
        else:
            raise AssertionError("new intent accepted")
        assert owner.execute("SELECT count(*) FROM intent").fetchone()[0] == 1
        calls = len(server.book)
        owner.execute(
            """UPDATE native_binding SET revoked_at=clock_timestamp()
                        WHERE (scope_id,resource_id,version)=(1,%s,%s) AND name='calculate'""",
            (worker.resource_id, worker.version),
        )
        expect(user.get(f"{BASE}/tasks/{accepted}/goal"), 409, "source_changed")
        expect(user.post(target, json=request, headers=key()), 409, "source_changed")
        run(db, owner, gateway, store, accepted, "authorization_changed")
        assert calls == len(server.book)
        assert snapshot(user, rid)["state"] == "partial"
        assert owner.execute("SELECT count(*) FROM goal_origin").fetchone()[0] == 2
        print(
            json.dumps(
                {
                    "case": "partial_fixture",
                    "new_write_intents": 0,
                    "post_revoke_model_calls": 0,
                    "source_retained": True,
                    "unavailable": 409,
                }
            ),
            flush=True,
        )
        assert (
            user.delete(
                f"{BASE}/conversations/{first['conversation_id']}",
                headers={"Content-Type": "application/json"},
            ).status_code
            == 204
        )
        assert owner.execute("SELECT count(*) FROM goal_input").fetchone()[0] == 1
        print(json.dumps({"status": "PASS", "whole_conversation_removed": True}))


if __name__ == "__main__":
    main()
