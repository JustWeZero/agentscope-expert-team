"""Drive native calls, recipient-only waiting and resumed answer through the real runner."""

import asyncio
import json
import os
from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid4

import psycopg
import pytest
from integration import (
    ROOT,
    Broker,
    ChatResponse,
    Connection,
    Gateway,
    Objects,
    SecretStr,
    TextBlock,
    ToolCallBlock,
    actor_scope,
    agent_process,
    check,
    credentials,
    environment,
    execute,
    lab,
    pending_fixture,
    publish,
    queue,
    record,
    worker,
)

from app import tools
from app.gateway import Turn
from app.tools import native
from contracts.tools.native import PRESET_CHECK

DECLARED = (*native.SPECS, PRESET_CHECK)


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
            if callable(args):
                args = args()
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


@contextmanager
def probe(scope, prompt_id):
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as db:
        assert db.execute("SELECT current_user").fetchone() == ("aet_identity",)
        token = native.preset_probe.set(native.PresetProbe(db, scope, prompt_id))
        try:
            yield
        finally:
            native.preset_probe.reset(token)


def demotion(db, scope, member, target, task):
    def snapshot():
        return db.execute(
            "SELECT name, body, version FROM prompt_template WHERE prompt_id=%s AND owner_id IS NULL",
            (target,),
        ).fetchone()

    before = snapshot()
    assert before and before[2] == 1

    def demote():
        assert snapshot() == before
        assert (
            db.execute(
                "UPDATE principal SET is_admin=false WHERE principal_id=%s AND is_admin",
                (scope.principal_id,),
            ).rowcount
            == 1
        )
        return {}

    outcome, model, _, _, ticket = task(
        [
            (PRESET_CHECK, {"prompt_id": target, "body": "override"}),
            (PRESET_CHECK, {}),
            (PRESET_CHECK, demote),
        ]
    )
    assert outcome == "done", outcome
    assert model.answers == [
        {"error": "invalid_arguments"},
        {"allowed": True},
        {"error": "denied", "status": 403, "reason": "preset_forbidden"},
    ]
    assert snapshot() == before
    task_id = ticket.offer.message.task_id
    errors = db.execute(
        """SELECT error FROM tool_call JOIN tool_result USING(scope_id,task_id,call_id)
           WHERE scope_id=%s AND task_id=%s AND name=%s AND finished_at IS NOT NULL
           ORDER BY step_no""",
        (scope.scope_id, task_id, PRESET_CHECK),
    ).fetchall()
    assert errors == [("invalid_arguments",), (None,), ("denied",)]
    assert db.execute(
        """SELECT operation, resource_id, outcome FROM management_event
           WHERE scope_id=%s AND channel='tool'""",
        (scope.scope_id,),
    ).fetchall() == [("prompt.update", target, "denied")]
    assert not check(member.get("settings"), 200).json()["manage_presets"]
    assert check(
        member.patch("settings", json={"send_mode": "ctrl_enter"}), 200
    ).json() == {"send_mode": "ctrl_enter"}
    record(
        "demotion",
        task=task_id,
        replies=model.answers,
        unchanged=True,
        preset_version=before[2],
        denied_audits=1,
        personal="ctrl_enter",
    )


def revoke_each(db, turn):
    release, prompt = turn.read()
    assert set(turn.tools) == set(DECLARED)
    assert {d["function"]["name"] for d in prompt.tools} == set(turn.tools)
    remaining = turn.tools.copy()
    for name, binding in turn.tools.items():
        with turn.authorized() as scope:
            tools.authorize(turn, scope, binding)
        assert (
            db.execute(
                """UPDATE native_binding SET revoked_at=clock_timestamp()
               WHERE (scope_id,resource_id,version,name)=(%s,%s,%s,%s)""",
                (scope.scope_id, release.resource_id, release.version, name),
            ).rowcount
            == 1
        )
        remaining.pop(name)
        with turn.authorized() as scope:
            with pytest.raises(tools.Denied):
                tools.authorize(turn, scope, binding)
            assert tools.visible(turn.db, scope, release) == remaining
    assert not Turn(turn.db, turn.holder, turn.ticket, turn.broker).read()[1].tools
    record(
        "revocation", authorized_then_denied=sorted(turn.tools), fresh_declarations=0
    )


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
        person = credentials("member")
        invite = check(
            owner.post(
                "auth/invitations", json={"email": person["email"], "role": "admin"}
            ),
            201,
        ).json()
        account = check(
            member.post(
                "auth/register", json={**person, "invite_token": invite["invite_token"]}
            ),
            201,
        ).json()
        target = int(
            check(
                member.post(
                    "settings/prompts",
                    json={
                        "scope": "preset",
                        "name": "批次",
                        "body": uuid4().hex,
                    },
                ),
                201,
            ).json()["prompt_id"]
        )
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

        def task(calls):
            model = Script(broker, calls)
            holder, ticket = fixture["leases"]["start"](db, db, db, scope, release)
            store = Objects()
            with agent_process(db, ticket) as guest:
                outcome = asyncio.run(execute(guest, runner, model, store, ticket))
            return outcome, model, store, holder, ticket

        with pytest.raises(tools.Denied):
            publish(
                db,
                publisher,
                broker,
                route,
                context_limit=32768,
                native_tools=(PRESET_CHECK,),
            )
        with probe(scope, target):
            release = publish(
                db,
                publisher,
                broker,
                route,
                context_limit=32768,
                native_tools=DECLARED,
            )
            demotion(db, scope, member, target, task)
        assert native.visible(db, scope, release).keys() == native.SPECS.keys()
        record("probe_disabled", binding="denied", visible=False)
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
        value = {"key": "item", "expected_version": 0, "value": "local"}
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
        with probe(scope, target):
            holder, ticket = fixture["leases"]["start"](db, db, db, scope, release)
            revoke_each(db, Turn(runner, holder, ticket, broker))
        record("PASS")


if __name__ == "__main__":
    run()
