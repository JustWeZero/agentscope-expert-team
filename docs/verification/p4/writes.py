"""Check targeted local answers and the peer's unfiltered call count."""
from entries import (RUN, business, emit, execute, lab, members, publish, release,
                     request, submit, targets, trial, warehouse, write)


def check(state, peer):
    lab.dual.slot(state.admin)
    user = state.user
    ref = publish(user, peer, mode="jobs")
    aid, target = release(user, ref, "乙仓调拨")
    message = '{"quantity":3}'
    request(user, "chat/preview", target | {"read_only": True}, 409)
    proposal = request(user, "trials/plan", dict(agent_id=aid, revision=2, mode="live", message=message), 201)
    expired, = state.admin.execute(
        """INSERT INTO agent_trial_plan(scope_id,agent_id,draft_revision,mode,input_hash,approval_hash,expires_at)
           SELECT scope_id,agent_id,draft_revision,mode,input_hash,approval_hash,clock_timestamp()-interval '1 second'
           FROM agent_trial_plan WHERE plan_id=%s RETURNING plan_id""", (proposal["plan_id"],)
    ).fetchone()
    rejected = write(user, "trials", dict(plan_id=str(expired), message=message), 409)
    assert rejected["error"]["code"] == "plan_expired"
    assert proposal["external_fields"] == ["quantity"] and proposal["capability"]["subject"] == peer.subject
    assert not business(peer)
    plan, sim = trial(user, aid, message, "simulate")
    execute(state, sim)
    assert not business(peer)
    _, receipt = submit(user, target, "{}")
    execute(state, receipt, "waiting")
    root = receipt["root_id"]
    detail = "tasks/" + root
    q, = request(user, detail)["questions"]
    assert "quantity" in q["text"] and not business(peer)
    body = {k: q[k] for k in ("root_id", "revision_no", "task_id", "attempt_no", "question_id", "wait_version")}
    body.update(command="reply", answer=message)
    write(user, detail + "/replies", body | {"revision_no": 2}, 409)
    write(state.owner, detail + "/replies", body, 404)
    write(user, detail + "/replies", body)
    write(user, detail + "/replies", body, 409)
    RUN(state.db, state.admin, state.gateway, state.store, root, expected_epoch=2)
    def trace(task):
        return state.admin.execute(
            """SELECT h.operation_id,h.sources,h.subject,h.credential_version,o.observation
               FROM mcp_trace h JOIN operation o USING(scope_id,task_id,operation_id)
               WHERE h.root_id=%s""", (task["root_id"],)
        ).fetchone()
    oid, sources, subject, version, outcome = trace(receipt)
    assert outcome == "accepted" and sources == {"quantity": "question:" + q["question_id"]}
    assert [row["arguments"] for row in business(peer)] == [{"quantity": 3, "operation_id": str(oid)}]
    emit("X40-question", root=root, oid=oid, sources=sources, subject=subject, credential_version=version,
         result=outcome, submitted=1, stale=409, wrong_user=404, repeated=409)
    _, live = trial(user, aid, message)
    execute(state, live)
    assert trace(live)[4] == "accepted" and len(business(peer)) == 2
    oid = str(trace(live)[0])
    path = "tasks/" + live["root_id"] + "/operations/" + oid
    trial_path = "trials/" + live["id"] + "/" + path
    request(user, path, status=404)
    request(user, "trials/" + sim["id"] + "/" + path, status=404)
    assert request(user, trial_path)["observation"] == "accepted"
    assert request(user, trial_path + "/context")["tool"] == "transfer"
    peer.complete(oid)
    assert request(user, trial_path + "/verify", {"revision_no": 1})["observation"] == "succeeded"
    assert business(peer)[-1]["tool"] == "status"
    emit("X40-isolation", trial=live["id"], oid=oid, formal=404, other_trial=404, own="succeeded")
    peer.fault("drop")
    _, drop = submit(user, target, message)
    execute(state, drop, "tool_unknown")
    assert trace(drop)[4] == "unknown" and sum(e["posted"] for e in business(peer)) == 3
    emit("X40-trial", simulated=0, read_only=0, expired=0, live=trace(live)[0], drop=trace(drop)[0], total=3)


if __name__ == "__main__":
    with members() as state, warehouse("jobs") as peer, targets(peer):
        check(state, peer)
