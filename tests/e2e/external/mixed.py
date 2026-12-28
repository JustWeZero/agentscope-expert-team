"""M4. Real supervisor, native A and out-of-process MCP B using member-owned instances."""

import json
import os
import sys
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / p) for p in ("tests/e2e/p3", "docs/verification/p4")]
from live import (
    claim,
    emit,
    live_model,
    members,
    publish_model,
    request,
    rows,
    run,
    write,
)
from entries import business, publish, release, submit, targets, trial, warehouse

DEFS = "workspace/agent-definitions"
DAY = "2026-12-01"


def define(user, model, name, kind, **kw):
    aid = write(user, DEFS, dict(kind=kind, name=name, model=model, **kw), 201)["id"]
    path = DEFS + "/" + aid
    tag = user.get(path + "/draft").raise_for_status().headers["etag"]
    write(user, path + "/releases", {"name": name + "第一版"}, tag=tag)
    return dict(origin="shared", id=aid, version=1)


def pick(user, ref, mode="supervisor"):
    (target,) = [
        i
        for i in request(user, "chat/targets")["items"]
        if (i["origin"], i["agent_id"], i["version"])
        == (ref["origin"], ref["id"], ref["version"])
    ]
    return dict(resource_id=target["resource_id"], version=target["version"], mode=mode)


def setup(state, peer, jobs=False, double=False):
    owner, model = state.owner, state.model_ref
    mode = "jobs" if jobs else "query"
    title = "调拨" if jobs else "库存"
    ref = publish(owner, peer, name="乙仓" + title, mode=mode, shared=True)
    aid, _ = release(owner, ref, name="乙仓" + title + "专员", workspace=True)
    b = dict(origin="shared", id=aid, version=1)
    a = define(
        owner,
        model,
        "甲仓" + title + "专员",
        "native",
        instructions="你负责甲仓。只根据盘点记录答复，2026-12-01 和 2026-12-02 均为7件。"
        '只输出 JSON 对象，格式 {"conditions":{"日期":"YYYY-MM-DD"},"数量":7}。',
    )
    steps = [dict(key="甲仓", candidate=a, allowed_tools=[], output_fields=["数量"])]
    keys = ["乙仓", "乙仓补单"] if double else ["乙仓"]
    for key in keys:
        steps.append(
            dict(
                key=key,
                candidate=b,
                allowed_tools=[ref["tool"]],
                read_only=not jobs,
                input_fields=["quantity" if jobs else "date"],
                output_fields=["id" if jobs else "数量"],
            )
        )
    instructions = (
        "首次按 policy.steps 中的原顺序同时派工给所有专员。第一项 key 甲仓，其余放 additional_steps，"
        "按每步不同的 candidate 原样复制。所有步骤 inputs 包含字段 日期，值为用户指定的 YYYY-MM-DD。"
        "甲仓 inputs 只填日期。禁止额外字段。"
        + (
            "乙仓 inputs 另填 quantity 为整数 3，若有乙仓补单则该项 quantity 为整数 4。"
            "已提交的任务只按回执说明受理状态，未知不可重发。"
            if jobs
            else "乙仓 inputs 另填英文键 date，值与日期相同。两个专员都已完成时立即交付以日期开头的中文比较结论，"
            "包含甲仓和乙仓实际数量及差值，均用阿拉伯数字。禁止重算。"
        )
        + "有进行中的步骤时只等待。"
    )
    sup = define(
        owner,
        model,
        title + "主管",
        "supervisor",
        candidates=[a, b],
        team=dict(common_conditions=["日期"], steps=steps),
        instructions=instructions,
    )
    return sup, a, b, ref


def schedule(state, root, outcome, *, external=False):
    t = perf_counter()
    ticket = claim(state, root)
    started = perf_counter()
    report = run(state, ticket, outcome, external=external)
    emit(
        "M4-run",
        root=root,
        task=report["task"],
        external=external,
        queue_ms=round((started - t) * 1000, 3),
        worker_ms=round((perf_counter() - started) * 1000, 3),
        outcome=outcome,
    )
    return report


def start(state, user, peer, refs, day, *, receipt=None):
    sup, a, b, ref = refs
    previous = len(business(peer))
    jobs = ref["tool"] == "transfer"
    if not receipt:
        choice = pick(user, sup)
        goal = day + (
            " 盘点甲仓并执行乙仓既定调拨步骤，每步仅一次。"
            if jobs
            else " 比较甲仓与乙仓同日库存，谁多几件？"
        )
        begin = perf_counter()
        plan, receipt = submit(user, choice, goal)
        admission = round((perf_counter() - begin) * 1000, 3)
        (cap,) = plan["delegated"]
        assert (
            cap["tool"] == ref["tool"]
            and cap["subject"] == peer.subject
            and cap["candidate"] == b
        )
        assert cap["fields"] == (["quantity"] if jobs else ["date"])
        assert peer.token not in str(plan)
        emit(
            "M4-preview",
            root=receipt["root_id"],
            admission_ms=admission,
            target=choice,
            candidate=b,
            actions=cap["actions"],
            fields=cap["fields"],
            subject=cap["subject"],
            writable=plan["writable"],
            notice=plan["verification_notice"],
        )
    root = receipt["root_id"]
    for _ in range(3):
        schedule(state, root, "waiting")
        tree = rows(state, root)
        detail = state.admin.execute(
            "SELECT action,feedback FROM supervisor_decision WHERE task_id=%s ORDER BY decision_no DESC LIMIT 1",
            (tree[0][0],),
        ).fetchone()
        emit("M4-decision", root=root, decision=detail, tree=tree)
        if len(tree) > 1:
            break
        assert detail[0] == "revise"
    assert len(tree) >= 3 and not business(peer)[previous:]
    return receipt


def graph(state, root):
    tasks = state.admin.execute(
        """
        SELECT t.scope_id,t.task_id,t.resource_id,t.version,t.state,i.instance_id,d.step_key,d.allowed_tools,
               s.inputs,o.body,o.final_request_id::text,o.mcp_request_id::text,h.operation_id,
               h.credential_version,h.subject,h.sources
          FROM task t JOIN delegated_tools d ON (d.scope_id,d.target_id)=(t.scope_id,t.task_id)
          JOIN delegation_step s ON (s.scope_id,s.task_id)=(t.scope_id,t.task_id)
          JOIN task_instance i ON (i.scope_id,i.task_id)=(t.scope_id,t.task_id)
          LEFT JOIN expert_output o ON (o.scope_id,o.task_id,o.attempt_no)=(t.scope_id,t.task_id,t.attempt_no)
             AND o.final_request_id IS NOT NULL
          LEFT JOIN mcp_trace h ON (h.scope_id,h.task_id)=(t.scope_id,t.task_id)
          WHERE t.root_id=%s ORDER BY t.task_id""",
        (root,),
    )
    return [dict(zip([c.name for c in tasks.description], row)) for row in tasks]


def query(state, peer, refs, user, other, day):
    offset = len(business(peer))
    receipt = start(state, user, peer, refs, day)
    root = receipt["root_id"]
    schedule(state, root, "done")
    schedule(state, root, "done", external=True)
    children = graph(state, root)
    emit("M4-graph", root=root, children=children, events=business(peer)[offset:])
    a, b = children
    (event,) = business(peer)[offset:]
    assert (
        event["arguments"] == {"date": day}
        and event["subject"] == peer.subject
        and event["version"] == 1
    )
    assert b["mcp_request_id"] and b["mcp_request_id"] == b["final_request_id"]
    assert b["allowed_tools"] == ["stock_agent"] and a["allowed_tools"] == []
    assert (
        json.loads(b["body"])["ref"] == event["ref"]
        and a["instance_id"] != b["instance_id"]
    )
    assert not state.admin.execute(
        "SELECT 1 FROM model_call WHERE task_id=%s", (b["task_id"],)
    ).fetchone()
    schedule(state, root, "done")
    view = request(user, "tasks/" + root)
    answer = view["answer"].replace(" ", "")
    sources = [
        (s["key"], s["task_id"], s["ref"], s["version"]) for s in view["sources"]
    ]
    emit(
        "M4-delivery",
        root=root,
        sources=sources,
        answer=answer,
        final=view["final_result_ref"],
    )
    assert view["state"] == "done" and not view["unmet_requirements"]
    assert {int(s[1]) for s in sources} == {a["task_id"], b["task_id"]}
    number = 12 if day == DAY else 10
    assert (
        all(
            k in answer.removeprefix(day)
            for k in ("甲", "乙", "7", str(number), str(number - 7))
        )
        and day in answer
    )
    for client in [other, state.owner]:
        for link in (
            "tasks/" + root,
            "conversations/" + receipt["conversation_id"],
            "files?root_id=" + root,
        ):
            request(client, link, status=404)
    return a["scope_id"], b["resource_id"], b["instance_id"]


def compare(state, peer, refs):
    user = state.user
    aid, direct = release(user, refs[3], name="我的乙仓查询")
    message = json.dumps({"date": DAY})
    (cap,) = request(user, "chat/preview", pick(user, refs[0]))["delegated"]
    for entry in ("simulate", "live", "mention"):
        begin = perf_counter()
        if entry == "mention":
            plan, receipt = submit(user, direct, message)
        else:
            plan, receipt = trial(user, aid, message, entry)
        elapsed = round((perf_counter() - begin) * 1000, 3)
        assert all(cap[key] == value for key, value in plan["capability"].items())
        schedule(state, receipt["root_id"], "done", external=True)
        result = (
            request(user, "tasks/" + receipt["root_id"])
            if entry == "mention"
            else request(user, "trials/" + receipt["id"])["snapshot"]
        )
        assert len(business(peer)) == {"simulate": 0, "live": 1, "mention": 2}[entry]
        if entry != "simulate":
            assert json.loads(result["answer"])["ref"] == "stock-B-" + DAY
            assert business(peer)[-1]["arguments"] == {"date": DAY}
        emit(
            "M4-compare",
            entry=entry,
            root=receipt["root_id"],
            admission_ms=elapsed,
            actions=cap["actions"],
            subject=cap["subject"],
            fields=cap["fields"],
            result=result["answer"],
            total=len(business(peer)),
        )


def main():
    service = live_model()
    assert service.provider == "deepseek"
    with (
        members() as state,
        patch.dict(os.environ, AET_MODEL_TARGETS=json.dumps([service.target])),
        warehouse() as peer,
        targets(peer),
    ):
        publish_model(state, service)
        request(state.third, "auth/register", state.accounts["third"], 201)
        request(state.third, "auth/workspace", {"workspace_id": state.public})
        refs = setup(state, peer)
        assert not business(peer)
        compare(state, peer, refs)
        left = query(state, peer, refs, state.user, state.third, DAY)
        right = query(state, peer, refs, state.third, state.user, "2026-12-02")
        assert all(a != b for a, b in zip(left, right)) and len(business(peer)) == 4
        emit(
            "M4-live",
            model=service.model,
            provider=service.provider,
            scopes=[left, right],
            calls=4,
            cross_member=404,
            events=business(peer),
        )


if __name__ == "__main__":
    main()
