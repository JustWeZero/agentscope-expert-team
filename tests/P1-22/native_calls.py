"""Drive native calls, recipient-only waiting and resumed answer through the real runner."""

import asyncio
import json
from datetime import timedelta
from uuid import uuid4

from integration import (
    ROOT,
    Objects,
    lab,
    actor_scope,
    agent_process,
    worker,
    check,
    credentials,
    environment,
    pending_fixture,
    publish,
    Broker,
    Connection,
    Gateway,
    ChatResponse,
    TextBlock,
    ToolCallBlock,
    SecretStr,
    execute,
    queue,
    record,
)

from app.tools import native


class Script(Gateway):
    def __init__(self, broker, actions):
        super().__init__(broker)
        self.actions = actions
        self.answers = []

    async def _request(self, route, expert, prompt, result, delta, elapsed, *rest):
        result.generation_id = str(result.request_id)
        result.first_ms = elapsed()
        if prompt.exchanges:
            self.answers.append(json.loads(prompt.exchanges[-1]["content"]))
        if self.actions:
            name, args = self.actions.pop(0)
            content = [
                ToolCallBlock(
                    id=uuid4().hex,
                    name=name,
                    input=json.dumps(args, separators=(",", ":")),
                )
            ]
        else:
            content = [TextBlock(text="ok")]
        return ChatResponse(id=result.generation_id, is_last=True, content=content)


def run():
    fixture = pending_fixture()
    with (
        environment() as (url, db, key),
        lab.client(url) as owner,
        lab.client(url) as member,
        worker(db) as runner,
    ):
        for grants in ("model", "checkpoint"):
            db.execute((ROOT / f"db/{grants}_grants.sql").read_text(encoding="utf8"))
        root = check(
            owner.post("auth/setup", json=credentials("owner") | {"setup_key": key}),
            201,
        ).json()
        account = check(
            member.post("auth/register", json=credentials("member")), 201
        ).json()
        scope, publisher = (actor_scope(db, info) for info in (account, root))
        db.execute(
            "INSERT INTO queue_policy VALUES (1,%s,true,20,20,'sandbox')",
            (scope.workspace_id,),
        )
        route = Connection(
            scope,
            uuid4(),
            "fixture",
            "number",
            "controlled",
            "http://127.0.0.1:8169/v1/chat/completions",
            uuid4(),
        )
        broker = Broker("controlled", [(route, SecretStr("fixture-only"))])
        release = publish(
            db,
            publisher,
            broker,
            route,
            context_limit=32768,
            native_tools=tuple(native.SPECS),
        )

        def task(calls):
            model = Script(broker, calls)
            holder, ticket = fixture["leases"]["start"](db, db, db, scope, release)
            store = Objects()
            with agent_process(db, ticket) as guest:
                outcome = asyncio.run(execute(guest, runner, model, store, ticket))
            return outcome, model, store, holder, ticket

        outcome, model, *_ = task(
            [
                ("calculate", {"expression": "(7+2)*0.1"}),
                ("current_date", {}),
                ("inbox", {}),
                ("history", {}),
            ]
        )
        assert outcome == "done", outcome
        assert model.answers[0] == {"value": "0.9"} and model.answers[1]["date"]
        assert model.answers[2:] == [{"questions": []}, {"messages": []}]
        record("read", calls=4)
        value = dict(key="item", expected_version=0, value="local")
        outcome, model, *_ = task(
            [("remember", value), ("remember", value), ("recall", {"key": "item"})]
        )
        assert outcome == "done", outcome
        assert model.answers == [
            {"version": 1},
            {"error": "version_conflict"},
            {"value": "local", "version": 1},
        ]
        record("memory", stale_write="version_conflict")
        outcome, model, store, holder, previous = task(
            [("ask_user", {"question": "请提供批次编号。"})]
        )
        assert outcome == "waiting", outcome
        assert check(owner.get("questions"), 200).json()["questions"] == []
        (question,) = check(member.get("questions"), 200).json()["questions"]
        payload = {
            k: v
            for k, v in question.items()
            if k not in ("recipient_id", "text", "conversation_id")
        }
        payload.update(command="reply", answer="三")
        path = "tasks/" + question["root_id"] + "/replies"
        check(
            member.post(path, json=payload, headers={"Idempotency-Key": uuid4().hex}),
            200,
        )
        check(
            member.post(path, json=payload, headers={"Idempotency-Key": uuid4().hex}),
            409,
        )
        offer = queue.scan(runner, holder)
        assert offer and offer.message.task_id == previous.offer.message.task_id
        ticket = queue.claim(runner, holder, offer, timedelta(seconds=120))
        assert ticket and queue.apply(runner, holder, ticket, "start")
        with agent_process(db, ticket) as guest:
            outcome = asyncio.run(execute(guest, runner, model, store, ticket))
        assert outcome == "done" and model.answers == [{"answer": "三"}], outcome
        record("question", answered=1, duplicate=409, task=offer.message.task_id)
        db.execute(
            "UPDATE native_binding SET revoked_at=clock_timestamp() WHERE name='calculate'"
        )
        assert "calculate" not in native.visible(db, scope, release)
        record("PASS")


if __name__ == "__main__":
    run()
