"""X29 / X40. Two local parameter questions under a real supervisor survive API restart."""

import json
import os
from unittest.mock import patch

from mixed import (
    business,
    define,
    emit,
    graph,
    live_model,
    members,
    pick,
    publish,
    publish_model,
    release,
    request,
    schedule,
    submit,
    targets,
    warehouse,
    write,
)
from warehouses import endpoint


def check(state, peer):
    user = state.user
    pin = publish(state.owner, peer, shared=True, mode="jobs")
    aid, _ = release(state.owner, pin, name="乙仓调拨", workspace=True)
    ref = dict(origin="shared", id=aid, version=1)
    sup = define(
        state.owner,
        state.model_ref,
        "两笔调拨主管",
        "supervisor",
        candidates=[ref],
        instructions="用户没有提供两笔调拨的件数。首次必须同时派工，按顺序分给两步。不要猜测件数，两项的 inputs 均为空对象 {}，由各自的专家向用户询问。禁止代答或重复派工。两笔都受理后仅告知已受理。",
        team=dict(
            steps=[
                dict(
                    key=k,
                    candidate=ref,
                    allowed_tools=["transfer"],
                    output_fields=["id"],
                )
                for k in ("乙仓一单", "乙仓二单")
            ]
        ),
    )
    _, receipt = submit(
        user, pick(user, sup), "提交乙仓两笔调拨，数量分别由我在派工后补充。"
    )
    root = receipt["root_id"]
    url = "tasks/" + root
    schedule(state, root, "waiting")
    schedule(state, root, "waiting", external=True)
    schedule(state, root, "waiting", external=True)
    with endpoint(user) as before:
        saved = request(user, "questions")["questions"]
        assert len(saved) == 2 and all("quantity" in item["text"] for item in saved)
        assert not business(peer)
    replies = {}
    with endpoint(user) as after:
        assert before != after and saved == request(user, "questions")["questions"]
        for n, q in enumerate(
            sorted(saved, key=lambda q: int(q["task_id"]), reverse=True), 1
        ):
            answer = {
                k: q[k]
                for k in (
                    "root_id",
                    "task_id",
                    "attempt_no",
                    "revision_no",
                    "question_id",
                    "wait_version",
                )
            }
            answer.update(command="reply", answer=json.dumps({"quantity": n + 2}))
            write(user, url + "/replies", answer | {"revision_no": 2}, 409)
            write(state.owner, url + "/replies", answer, 404)
            write(user, url + "/replies", answer)
            write(user, url + "/replies", answer, 409)
            replies[int(q["task_id"])] = (q["question_id"], n + 2)
        assert not request(user, "questions")["questions"] and not business(peer)
    for _ in range(2):
        worker = schedule(state, root, "done", external=True)
        assert int(worker["epoch"]) == 2
    children = graph(state, root)
    events = business(peer)
    assert len(children) == len(events) == 2
    for child in children:
        qid, amount = replies[child["task_id"]]
        assert child["sources"] == {"quantity": "question:" + qid}
        assert (
            sum(
                e["arguments"]
                == dict(quantity=amount, operation_id=str(child["operation_id"]))
                for e in events
            )
            == 1
        )
    emit(
        "M4-questions",
        api_pids=[before, after],
        reply_order=list(replies),
        children=children,
        events=events,
        stale=409,
        repeated=409,
        wrong_user=404,
        submissions_before_reply=0,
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
        check(state, peer)
