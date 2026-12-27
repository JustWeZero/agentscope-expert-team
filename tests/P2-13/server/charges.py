"""Shared model caller, attempt isolation, trial accounting, and missing counters."""

import json
import os
import sys
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import psycopg
import pytest

sys.path.insert(1, str(Path(__file__).resolve().parents[2] / "P2-14/server"))
from lifecycle import claim, fail_before_connect
from performance import answer, chat, emit, lab, members, reported, request, totals
from scopes import once, queue

from app.models.responses import Responses
from app.models.stream import Stream
from app.usage import TOTALS
from contracts.models import Blocked


def protocol():
    doc = {
        "id": "resp-1",
        "model": "test",
        "status": "completed",
        "output": [
            {
                "type": "message",
                "id": "msg-1",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "done"}],
            }
        ],
        "usage": {
            "input_tokens": 12,
            "output_tokens": 5,
            "input_tokens_details": {"cached_tokens": 8},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
    }
    usage = Responses("test", "secret").document(json.dumps(doc).encode()).usage
    assert usage.metadata == {"cached": 8, "reasoning": 0, "estimated": False}
    for bad in (
        totals(10, 4, cached=-1),
        totals(10, 4, reasoning=5),
        totals(10, 4, cached=True),
        totals(10, 4, cached=11),
        totals(10, 4, reasoning="3"),
        totals(10, 4, estimated=1),
    ):
        with pytest.raises(Blocked) as e:
            Stream("test", "key")._usage(bad, "prompt_tokens", "completion_tokens")
        assert e.value.code == "invalid_usage"
    emit("protocol", responses=True, rejected=6)


def intervals(db):
    with db.cursor(row_factory=psycopg.rows.dict_row) as cursor:
        values = cursor.execute(
            f"""SELECT {TOTALS} FROM (
               SELECT 'initial' AS purpose,false AS late_guide,false AS retry,false AS retry_safe,true AS sent,
                      false AS estimated,'2026-01-01'::timestamptz+a*interval '1 second' AS started_at,
                      '2026-01-01'::timestamptz+b*interval '1 second' AS finished_at,
                      0 AS input_tokens,0 AS output_tokens,NULL::int AS cached_tokens,NULL::int AS reasoning_tokens
               FROM (VALUES (0,4),(1,2),(3,7),(8,9)) AS laps(a,b)
            ) t"""
        ).fetchone()
    assert values["elapsed_ms"] == 8000 and values["input_tokens"] == 0
    assert values["reported_tokens"] == 0 and values["cached_tokens"] is None
    emit("intervals", sum_ms=10000, union_ms=values["elapsed_ms"], uncounted_cache=None)


def run_trial(state, aid):
    user = state.user
    doc = request(user, f"agents/{aid}/draft")
    plan = {
        "agent_id": aid,
        "revision": doc["revision"],
        "mode": "live",
        "message": "试跑专用内容",
    }
    preview = request(user, "trials/plan", plan, 201)
    trial = request(
        user,
        "trials",
        {"plan_id": preview["plan_id"], "message": plan["message"]},
        201,
        **once(),
    )
    holder = lab.dual.slot(state.admin)
    offer = queue.scan(state.db, holder)
    ticket = queue.claim(state.db, holder, offer, timedelta(seconds=120))
    assert ticket and queue.apply(state.db, holder, ticket, "start")
    with reported(totals(9, 6, cached=4, reasoning=2, estimated=True)):
        lab.run(state, ticket)
    assert request(user, "trials/" + trial["id"])["snapshot"]["state"] == "done"


def attempts(state, selection):
    user = state.user
    start = len(state.model.book)
    path, retry, _ = fail_before_connect(state, selection)
    root = path.split("/")[-1]
    url = "usage?root_id=" + root
    initial = request(user, url)["total"]
    assert (
        initial["calls"] == 0
        and initial["pre_send"] == 1
        and initial["input_tokens"] is None
    )
    k = once()
    receipt = request(user, path + "/retry", retry, **k)
    before = request(user, url)["total"]
    assert before["missing_attempts"] == 1 and before["input_tokens"] is None
    ticket = claim(state, lab.dual.slot(state.admin), {"root_id": root})
    with reported(totals(12, 7, cached=2, reasoning=1)):
        lab.run(state, ticket)
    assert request(user, path + "/retry", retry, **k) == receipt
    report = request(user, url)
    new, prior = report["items"]
    assert new["attempt_no"] == 2 and new["calls"] == new["retries"] == 1
    assert new["initial_tokens"] == new["retries_tokens"] == 19
    assert prior["attempt_no"] == 1 and prior["calls"] == 0 and prior["pre_send"] == 1
    assert report["total"]["reported_tokens"] == 19 and report["total"]["calls"] == 1
    assert len(state.model.book) == start + 1
    emit(
        "retry",
        pre_send=1,
        attempts=2,
        additional_http=1,
        tokens=19,
        receipt_replay=True,
    )
    return root


def reconcile(state, user, *, trial):
    account = "trial" if trial else "formal"
    owner = state.owner
    url = "usage/shared?account=" + account
    request(user, url, status=403)
    assert request(owner, "usage?account=" + account)["items"] == []
    shared = request(owner, url)
    (item,) = shared["items"]
    expected = 1 if trial else 3
    assert item["calls"] == expected and item["version"] == 1
    base = (
        f"usage/shared/requests?account={account}&asset_id={item['asset_id']}&version=1"
    )
    request(user, base, status=403)
    rows = request(owner, base)["items"]
    assert len(rows) == len({r["request_id"] for r in rows}) == expected
    uid = request(user, "auth/me")["principal_id"]
    assert all(r["principal_id"] == uid for r in rows)
    for row in rows:
        assert request(owner, base + "&provider=" + row["provider_request_id"])[
            "items"
        ] == [row]
        assert any(
            (r["client"], r["provider"])
            == (row["request_id"], row["provider_request_id"])
            for r in state.model.book
        )
    assert not request(owner, base + "&provider=not-found")["items"]
    assert not request(owner, base.replace("version=1", "version=2"))["items"]
    payload = str((shared, rows))
    assert all(
        key not in payload
        for key in (
            "task_id",
            "root_id",
            "conversation_id",
            "trial_id",
            "generation_id",
            "binding_ref",
            "试跑专用内容",
            "核验稿件",
            state.model.secret,
            state.model.base,
        )
    )
    emit(
        "reconcile",
        account=account,
        actor=True,
        version=item["version"],
        receipts=expected,
        private_fields=False,
    )
    return rows


def privileges(state, root):
    user = state.user
    request(user, "usage?account=trial&account=formal", status=422)
    request(user, "usage?scope_id=1", status=422)
    request(user, "usage", status=401, Authorization="Bearer invalid")
    request(user, "usage", status=403, **{"X-Workspace-Id": "99999"})
    assert request(state.owner, "usage?root_id=" + root)["items"] == []
    admin = state.admin
    caller = request(user, "auth/me")["principal_id"]
    sid = admin.execute(
        "SELECT scope_id FROM membership WHERE workspace_id=%s AND principal_id=%s",
        (int(state.public), int(caller)),
    ).fetchone()[0]
    with psycopg.connect(os.environ["TASK_DATABASE_URL"], autocommit=True) as task:
        task.execute("SELECT set_config('app.scope_id',%s,false)", (str(sid),))
        assert task.execute("SELECT count(*) FROM shared_usage").fetchone() == (0,)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            task.execute("SELECT * FROM model_call")
    with pytest.raises(psycopg.errors.CheckViolation):
        admin.execute(
            "UPDATE model_call SET cached_tokens=NULL WHERE scope_id=%s", (sid,)
        )
    emit(
        "security",
        wrong_space=403,
        bad_credential=401,
        table_read=False,
        immutable=True,
    )


def exercise(state):
    intervals(state.admin)
    user = state.user
    aid, rid = chat.bind(user, state.model_ref)
    selection = {"resource_id": str(rid), "version": 1, "mode": "chat"}
    with patch.object(lab.Handler, "chat", answer):
        with reported(totals(0, 0, cached=0, reasoning=0)):
            measured = chat.run(state, chat.command(user, selection))
        missing = chat.run(state, chat.command(user, selection))
        zero = request(user, "usage?root_id=" + measured["root_id"])["total"]
        unknown = request(user, "usage?root_id=" + missing["root_id"])["total"]
        for key in (
            "input_tokens",
            "output_tokens",
            "cached_tokens",
            "reasoning_tokens",
        ):
            assert zero[key] == 0 and unknown[key] is None
        assert unknown["unknown"] == 1 and zero["reported"] == 1
        root = attempts(state, selection)
        formal = request(user, "usage")
        run_trial(state, aid)
    assert len(state.model.book) == 4
    assert request(user, "usage") == formal
    assert (
        formal["total"]["reported_tokens"] == 19
        and formal["total"]["input_tokens"] is None
    )
    assert formal["total"]["unknown"] == 1 and formal["total"]["calls"] == 3
    trial = request(user, "usage?account=trial")["total"]
    assert trial["estimated_tokens"] == 15 and trial["calls"] == 1
    rows = reconcile(state, user, trial=False) + reconcile(state, user, trial=True)
    assert all(
        s not in str(formal)
        for r in rows
        for s in (r["request_id"], r["provider_request_id"])
    )
    privileges(state, root)
    emit("PASS", formal=3, trial=1, missing=1, measured_zero=1, duplicates=0)
    return root


if __name__ == "__main__":
    protocol()
    with members() as state:
        exercise(state)
