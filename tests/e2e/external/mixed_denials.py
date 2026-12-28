"""M4. Compare live service refusal with a read-only supervisor's local refusal."""

import json
import os
from unittest.mock import patch

from mixed import (
    DAY,
    business,
    emit,
    graph,
    live_model,
    members,
    pick,
    publish_model,
    release,
    request,
    schedule,
    setup,
    start,
    submit,
    targets,
    trial,
    warehouse,
)


def run_cases(state, peer):
    user = state.user
    refs = setup(state, peer, jobs=True)
    target = pick(user, refs[0])
    aid, direct = release(user, refs[3], name="个人调拨")
    message = '{"quantity":3}'
    request(
        user,
        "trials/plan",
        dict(agent_id=aid, revision=2, mode="live", message=message, read_only=True),
        409,
    )
    request(user, "chat/preview", direct | {"read_only": True}, 409)
    goal = DAY + " 盘点甲仓，同时派出乙仓调拨3件。"
    plan, receipt = submit(user, target, goal, read_only=True)
    assert not plan.get("delegated") and not plan["writable"] and not business(peer)
    for restricted in (True, False):
        if restricted:
            start(state, user, peer, refs, DAY, receipt=receipt)
        else:
            peer.fault("reject")
            for mode in ("trial", "direct"):
                _, item = (
                    trial(user, aid, message)
                    if mode == "trial"
                    else submit(user, direct, message)
                )
                schedule(state, item["root_id"], "tool_denied", external=True)
                emit(
                    "M4-refused",
                    mode=mode,
                    root=item["root_id"],
                    event=business(peer)[-1],
                )
            receipt = start(state, user, peer, refs, DAY)
        root = receipt["root_id"]
        schedule(state, root, "done")
        schedule(state, root, "tool_denied", external=True)
        a, b = graph(state, root)
        assert a["state"] == "done" and json.loads(a["body"])["数量"] == 7
        assert b["state"] == "failed" and not b["body"]
        if restricted:
            assert not b["operation_id"] and not business(peer)
        else:
            assert len(business(peer)) == 3
            assert all(
                e["observation"] == "rejected"
                and not e["posted"]
                and set(e["arguments"]) == {"operation_id", "quantity"}
                for e in business(peer)
            )
            assert len({e["arguments"]["operation_id"] for e in business(peer)}) == 3
            statuses = state.admin.execute(
                "SELECT observation FROM operation ORDER BY operation_id"
            ).fetchall()
            assert statuses == [("failed",)] * 3, statuses
        emit(
            "M4-negative",
            read_only=restricted,
            root=root,
            children=[a, b],
            events=business(peer),
        )
        assert (
            user.delete("conversations/" + receipt["conversation_id"]).status_code
            == 204
        )


if __name__ == "__main__":
    service = live_model()
    assert service.provider == "deepseek"
    with (
        members() as state,
        patch.dict(os.environ, AET_MODEL_TARGETS=json.dumps([service.target])),
        warehouse("jobs") as peer,
        targets(peer),
    ):
        publish_model(state, service)
        run_cases(state, peer)
