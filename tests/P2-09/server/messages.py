"""PostgreSQL API verification for scoped task messages and exact reply links."""

import json
import sys
from pathlib import Path
from statistics import median
from uuid import uuid4

DESK = Path(__file__).resolve().parents[2] / "P2-06" / "server"
sys.path.insert(0, str(DESK))
from controls import BASE, SCOPE, action, expect, fixture, key, snapshot, submit

from app.catalog.presets import publish
from app.models.broker import Broker, Connection


def main():
    with fixture() as (_, db, user, outsider):
        route = Connection(SCOPE, uuid4(), "fixture", "local-test", "deterministic")
        expert = publish(
            db,
            SCOPE,
            Broker("deterministic", [(route, None)]),
            route,
            context_limit=8192,
        )
        sender, first, second = [
            expect(submit(user, expert))["root_id"] for _ in range(3)
        ]
        targets = expect(user.get(f"{BASE}/task-message-targets"))["items"]
        assert (
            len(targets) == 3
            and expect(outsider.get(f"{BASE}/task-message-targets"))["items"] == []
        )
        pins = {
            target["root_id"]: {
                k: v for k, v in target.items() if k not in {"name", "available"}
            }
            for target in targets
        }

        def send(
            client, root, kind, text, *, code=None, status=200, token=None, **fields
        ):
            return expect(
                client.post(
                    f"{BASE}/tasks/{root}/messages",
                    headers=key(token),
                    json={"kind": kind, "message": text, **fields},
                ),
                status,
                code,
            )

        def subscription(dest, mode="passive"):
            return expect(
                user.put(
                    f"{BASE}/tasks/{sender}/message-subscriptions",
                    json={
                        "recipient_root_id": dest,
                        "mode": mode,
                        "source": pins[sender],
                        "recipient": pins[dest],
                    },
                )
            )

        assert subscription(first)["mode"] == "passive"
        assert subscription(second, "follow")["recipient"] == pins[second]
        subscriptions = f"{BASE}/tasks/{sender}/message-subscriptions"
        assert [s["recipient"] for s in expect(user.get(subscriptions))["items"]] == [
            pins[first], pins[second]
        ]
        token = uuid4().hex
        posted = send(
            user, sender, "publish", "进度同步", token=token, source=pins[sender]
        )
        assert len(posted["items"]) == 2 and {
            m["recipient"]["root_id"] for m in posted["items"]
        } == {first, second}
        assert (
            send(user, sender, "publish", "进度同步", token=token, source=pins[sender])
            == posted
        )
        send(
            user,
            sender,
            "publish",
            "内容改变",
            token=token,
            status=409,
            code="idempotency_conflict",
        )
        expect(
            outsider.get(f"{BASE}/task-messages", params={"root_id": sender}),
            404,
            "not_found",
        )
        expect(
            outsider.post(
                f"{BASE}/task-messages/{posted['items'][0]['id']}/read", json={}
            ),
            404,
            "not_found",
        )
        assert (
            expect(user.get(f"{BASE}/task-messages", params={"limit": 1}))["next_after"]
            == posted["items"][0]["id"]
        )

        requests = [
            send(
                user,
                sender,
                "request",
                f"请求 {to}",
                recipient_root_id=to,
                source=pins[sender],
                recipient=pins[to],
            )["items"][0]
            for to in (first, second)
        ]
        for request in reversed(requests):
            dest = request["recipient"]["root_id"]
            reply_key = uuid4().hex
            reply = send(
                user,
                dest,
                "reply",
                "已收到",
                in_reply_to=request["id"],
                token=reply_key,
            )["items"][0]
            assert (
                reply["source"] == pins[dest]
                and reply["recipient"] == pins[sender]
                and reply["in_reply_to"] == request["id"]
            )
            assert (
                send(
                    user,
                    dest,
                    "reply",
                    "已收到",
                    in_reply_to=request["id"],
                    token=reply_key,
                )["items"][0]
                == reply
            )
            send(
                user,
                dest,
                "reply",
                "重复",
                in_reply_to=request["id"],
                status=409,
                code="request_already_replied",
            )
            read = f"{BASE}/task-messages/{request['id']}/read"
            receipt = expect(user.post(read, json={}))
            assert (
                receipt["read_at"]
                and expect(user.post(read, json={}))["read_at"] == receipt["read_at"]
            )

        saved = send(
            user, sender, "request", "等待新版本测试", recipient_root_id=first
        )["items"][0]
        before = snapshot(user, first)
        expect(
            user.post(
                f"{BASE}/tasks/{first}/revise",
                headers=key(),
                json={**action(before, "revise"), "message": "修改目标"},
            )
        )
        send(
            user,
            first,
            "reply",
            "过期回复",
            in_reply_to=saved["id"],
            status=409,
            code="stale_message_target",
        )
        send(
            user,
            sender,
            "request",
            "旧页定向发送",
            recipient_root_id=first,
            recipient=pins[first],
            status=409,
            code="stale_message_target",
        )
        assert expect(user.get(f"{BASE}/questions"))["questions"] == []
        assert db.execute("SELECT count(*) FROM task_message_follow_up").fetchone() == (
            0,
        )
        assert db.execute("SELECT count(*) FROM root_task").fetchone() == (3,)
        # The revised recipient no longer matches the subscription's pinned attempt.
        (remaining,) = expect(user.get(subscriptions))["items"]
        assert remaining["recipient"] == pins[second] and remaining["mode"] == "follow"
        assert (
            user.delete(
                f"{BASE}/tasks/{sender}/message-subscriptions/{second}"
            ).status_code
            == 204
        )
        assert expect(user.get(subscriptions))["items"] == []
        timings = [
            float(row[0])
            for row in db.execute(
                """SELECT round(extract(epoch FROM d.received_at-e.occurred_at)*1000,3)
                FROM task_message_delivery d JOIN event e
                  ON (e.scope_id,e.event_id)=(d.scope_id,d.source_event_id)
                ORDER BY d.delivery_id"""
            )
        ]
        assert len(timings) == 7 and min(timings) >= 0, timings
        print(
            json.dumps(
                {
                    "case": "messages",
                    "reversed_replies": 2,
                    "delivery_ms": timings,
                    "median_ms": median(timings),
                    "duplicate_replay": True,
                    "stale_attempt_denied": True,
                    "cross_user_denied": True,
                    "root_count": 3,
                    "pending_followups_from_read": 0,
                    "status": "PASS",
                }
            ),
            flush=True,
        )


if __name__ == "__main__":
    main()
