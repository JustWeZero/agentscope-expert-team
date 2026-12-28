"""G02 owner controls against the task API. Only temporary roles and synthetic operations."""

import runpy
import sys
from pathlib import Path
from uuid import uuid4

TESTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(TESTS / "P2-06/server"))
from controls import API, BASE, SCOPE, expect, fixture, snapshot, submit

from app.catalog.presets import publish
from app.models.broker import Broker, Connection

pending = runpy.run_path(str(TESTS / "P1-23/server/fixtures.py"))["pending"]


def main():
    with fixture() as (_, owner, member, other):
        route = Connection(SCOPE, uuid4(), "fixture", "local-test", "deterministic")
        expert = publish(
            owner,
            SCOPE,
            Broker("deterministic", [(route, None)]),
            route,
            context_limit=8192,
        )
        draft = API["create"](
            member,
            {
                "name": "写入提示",
                "kind": "native",
                "tools": [{"name": "remember"}],
                "instructions": "记录本人指定内容。",
                "model": {
                    "origin": "preset",
                    "id": str(expert.model_id),
                    "version": expert.model_version,
                },
            },
        )
        agent = BASE + "/agents/" + draft
        tag = member.get(agent + "/draft").headers["etag"]
        expect(
            member.post(
                agent + "/releases", headers={"If-Match": tag}, json={"name": "初版"}
            )
        )
        current = expect(member.get(agent + "/releases"))["releases"][0]
        target = {"resource_id": current["resource_id"], "version": 1, "mode": "chat"}
        preview = BASE + "/chat/preview"
        assert (
            "请勿重复提交"
            in expect(member.post(preview, json=target))["verification_notice"]
        )
        assert not expect(member.post(preview, json=target | {"read_only": True}))[
            "verification_notice"
        ]
        receipt = expect(submit(member, expert))
        root = receipt["root_id"]
        ref = pending(owner, int(root))
        (first,) = snapshot(member, root)["verification"]
        assert first["query_ref"] == ref and first["channel"] == "original"
        url = f"{BASE}/tasks/{root}/operations/{first['operation_id']}"
        assert expect(member.get(url)) == first
        expect(other.get(url), 404)
        expect(other.post(url + "/stop", json={}), 404)
        expect(member.post(url + "/stop", json={"observation": "failed"}), 422)
        expect(member.get(url.replace(f"/tasks/{root}/", "/tasks/555/")), 404)
        stopped = expect(member.post(url + "/stop", json={}))
        assert stopped == first | {"tracking": "stopped"}
        assert expect(member.post(url + "/stop", json={})) == stopped
        assert snapshot(member, root)["verification"] == [stopped]
        pending(owner, int(root), queryable=False)
        history = BASE + "/conversations/" + receipt["conversation_id"]
        details = expect(member.get(history))
        assert details["pending_count"] == 2
        assert details["verification_ids"] == [ref]
        tracked, blind = details["pending_operations"]
        assert (
            tracked == stopped and blind["channel"] == "none" and not blind["query_ref"]
        )
        assert member.delete(history).status_code == 204
        expect(member.get(url), 404)
        expect(member.post(url + "/stop", json={}), 404)
        assert owner.execute("SELECT count(*) FROM verification").fetchone() == (2,)
        print(
            '{"case":"operations_api","other":404,"statement":422,"deleted":404,"retained":2,"status":"PASS"}'
        )


if __name__ == "__main__":
    main()
