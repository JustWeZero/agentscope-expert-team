"""Measure five requests per entry using one shared version and independent DeepSeek supervisor goals."""

import json
import os
from statistics import median
from time import perf_counter
from unittest.mock import patch

from mixed import (
    DAY,
    business,
    emit,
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
    trial,
    warehouse,
)


def measure(state, peer):
    user = state.user
    person, direct = release(
        user, publish(state.owner, peer, shared=True), name="个人核对"
    )
    ref = dict(origin="personal", id=person, version=1)
    from live import publish as personal

    sid, _ = personal(
        state,
        kind="supervisor",
        name="单仓主管",
        candidates=[ref],
        instructions="首次必须派给乙仓，inputs 只填 date 字段 2026-12-01。有回执后立即答复数量及引用。",
        team=dict(
            steps=[
                dict(
                    key="乙仓",
                    candidate=ref,
                    read_only=True,
                    allowed_tools=["stock_agent"],
                    input_fields=["date"],
                    output_fields=["quantity", "ref"],
                )
            ]
        ),
    )
    supervisor = pick(user, dict(origin="personal", id=sid, version=1))
    assert not business(peer)
    message = json.dumps({"date": DAY})
    samples = {key: [] for key in ("trial", "direct", "delegate")}
    for sequence in range(5):
        for key, series in samples.items():
            count = len(business(peer))
            begin = perf_counter()
            if key == "trial":
                _, receipt = trial(user, person, message)
            elif key == "direct":
                _, receipt = submit(user, direct, message)
            else:
                _, receipt = submit(user, supervisor, "请核对乙仓 " + DAY + " 的库存。")
            root = receipt["root_id"]
            admitted = perf_counter()
            if key == "delegate":
                schedule(state, root, "waiting")
            launch = perf_counter()
            worker = schedule(state, root, "done", external=True)
            finish = perf_counter()
            if key == "delegate":
                schedule(state, root, "done")
                view = request(user, "tasks/" + root)
                assert (
                    len(view["sources"]) == 1
                    and view["sources"][0]["task_id"] == worker["task"]
                )
            (event,) = business(peer)[count:]
            assert (
                event["arguments"] == {"date": DAY} and event["ref"] == "stock-B-" + DAY
            )
            ((queue,),) = state.admin.execute(
                "SELECT extract(epoch FROM claimed_at-eligible_at)*1000 FROM scheduler_dispatch_timing WHERE task_id=%s",
                (int(worker["task"]),),
            ).fetchall()
            values = dict(
                admission=round((admitted - begin) * 1000, 3),
                before_child=round((launch - admitted) * 1000, 3),
                eligible_to_claim=round(float(queue), 3),
                child_total=round((finish - launch) * 1000, 3),
                remote_business=round(event["handling_ns"] / 1e6, 4),
            )
            series.append(values)
            emit(
                "M4-timing",
                entry=key,
                sample=sequence + 1,
                root=root,
                task=worker["task"],
                ms=values,
                event=event,
            )
    assert len(business(peer)) == 15
    emit(
        "M4-medians",
        calls=15,
        writes=0,
        ms={
            key: {k: median(row[k] for row in series) for k in series[0]}
            for key, series in samples.items()
        },
    )


if __name__ == "__main__":
    service = live_model()
    assert service.provider == "deepseek"
    with (
        members() as state,
        patch.dict(os.environ, AET_MODEL_TARGETS=json.dumps([service.target])),
        warehouse() as peer,
        targets(peer),
    ):
        publish_model(state, service)
        measure(state, peer)
