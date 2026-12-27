"""The 0049 tree must not change a root's owner, instance or subscription pins."""

import json
import sys
from pathlib import Path
from uuid import uuid4

TESTS = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(TESTS / "P2-06/server"), str(TESTS / "P2-11/server")]
from controls import BASE, SCOPE, action, expect, fixture, key, snapshot, submit
from tree import seed

from app.catalog.presets import publish
from app.models.broker import Broker, Connection


def installed(db):
    route = Connection(SCOPE, uuid4(), "fixture", "local-test", "deterministic")
    return publish(
        db, SCOPE, Broker("deterministic", [(route, None)]), route, context_limit=8192
    )


def main():
    with fixture() as (_, db, user, outsider):
        expert = installed(db)
        first = expect(submit(user, expert))
        root, cid = first["root_id"], first["conversation_id"]
        path = f"{BASE}/tasks/{root}"
        children = seed(db, root, (expert.resource_id, expert.version))
        ids = [
            str(x[0])
            for x in db.execute("SELECT DISTINCT instance_id FROM task_instance")
        ]
        before = snapshot(user, root)
        assert len(ids) == 2 and before["instance_id"] not in ids
        assert [a["task_id"] for a in before["attempts"]] == [str(children["top"])]
        choices = expect(
            user.get(
                f"{BASE}/conversations/{cid}/instances",
                params={
                    "resource_id": str(expert.resource_id),
                    "version": expert.version,
                },
            )
        )
        assert [i["id"] for i in choices["items"]] == [before["instance_id"]]
        expect(
            submit(
                user, expert, conversation=cid, instance={"mode": "reuse", "id": ids[0]}
            ),
            409,
            "instance_unavailable",
        )
        other = expect(submit(user, expert, conversation=cid))["root_id"]
        assert snapshot(user, other)["instance_id"] not in ids
        assert expect(outsider.get(f"{BASE}/task-message-targets"))["items"] == []
        targets = expect(user.get(f"{BASE}/task-message-targets"))["items"]
        assert len(targets) == 2 and targets[0]["task_id"] == str(children["top"])
        sub = expect(
            user.put(
                path + "/message-subscriptions",
                json={"recipient_root_id": other, "mode": "follow"},
            )
        )
        assert sub["source"]["task_id"] == str(children["top"])
        forged = action(before, "revise") | {
            "message": "非法跨节点修改",
            "task_id": str(children["left"]),
        }
        expect(
            user.post(path + "/revise", json=forged, headers=key()), 409, "stale_action"
        )
        assert snapshot(user, root)["revision_no"] == 1
        expect(
            user.post(
                f"{BASE}/tasks/{other}/revise",
                headers=key(),
                json=action(snapshot(user, other), "revise")
                | {"message": "调整接收目标"},
            )
        )
        assert expect(user.get(path + "/message-subscriptions"))["items"] == []
        assert (
            expect(
                user.post(
                    path + "/messages",
                    headers=key(),
                    json={"kind": "publish", "message": "不自动转投"},
                )
            )["items"]
            == []
        )
        print(
            json.dumps(
                {
                    "status": "PASS",
                    "roots": 2,
                    "hidden_instances": len(ids),
                    "stale_deliveries": 0,
                }
            )
        )


if __name__ == "__main__":
    main()
