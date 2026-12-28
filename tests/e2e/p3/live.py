"""Run both the supervisor and its two warehouse tasks against the configured live model."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from warehouses import (
    DATE,
    claim,
    emit,
    lab,
    members,
    request,
    restart,
    rows,
    run,
    submit,
    write,
)

from deploy.dev.model import live_model


def publish(state, **definition):
    user = state.user
    aid = write(user, "agents", dict(**definition, model=state.model_ref), 201)["id"]
    path = f"agents/{aid}"
    tag = user.get(path + "/draft").raise_for_status().headers["etag"]
    write(user, path + "/releases", {"name": "盘点第一版"}, tag=tag)
    release = request(user, path + "/releases")["releases"][0]
    return aid, {"resource_id": release["resource_id"], "version": 1}


def publish_model(state, service):
    body = {
        "provider": service.provider,
        "model": service.model,
        "protocol": "chat",
        "stream": True,
        "context_limit": 32768 if service.provider == "deepseek" else 2048,
        "temperature": 0.0,
        "max_output_tokens": 512,
        "credential": service.secret,
    }
    entry = request(state.owner, "space-models", body, 201)
    path = "space-models/" + entry["id"]
    revision = {"version": entry["version"]}
    check = (
        state.owner.post(path + "/verify", json=revision, timeout=160)
        .raise_for_status()
        .json()
    )
    assert check["status"] == "verified", check["status"]
    request(state.owner, path + "/publish", revision)
    state.model_ref = dict(origin="shared", id=entry["id"], **revision)
    lab.dual.slot(state.admin)


def setup(state, service):
    publish_model(state, service)
    aid, expert = publish(
        state,
        name="库存专员",
        kind="native",
        tools=[{"name": "ask_user"}],
        instructions='按以下优先顺序执行第一条匹配的规则。1. 对话中已有 ask_user 的工具结果：甲仓的盘点日期已经确认，直接按答复中的日期和数量7输出 JSON，禁止重复提问。2. 甲仓尚无工具结果：调用 ask_user 询问甲仓盘点日期。3. 乙仓：只按输入日期查表，2026-12-01为12件，2026-12-02为10件，直接输出 JSON。4. 独立任务直接说你好。盘点只输出原始 JSON，格式 {"conditions":{"日期":"YYYY-MM-DD"},"数量":0}，实际使用 conditions 对象嵌套日期，数量在顶层。',
    )
    ref = {"origin": "personal", "id": aid, "version": 1}
    _, sup = publish(
        state,
        name="盘点主管",
        kind="supervisor",
        candidates=[ref],
        instructions='首次必须同时派工给同一库存专员核对甲仓、乙仓。首项 key 甲仓，additional_steps 里一项 key 乙仓。两项的 inputs 都填 {"日期":"2026-12-01"}，instruction 分别写清仓名。甲仓日期须专员询问用户确认。已有进行中任务时只等待。每仓只看最新任务的成功回执，旧版已被替代。仅在平台提示共同条件不一致时用甲仓回执为 basis 输出 recompute。两仓最新实报日期一致时立即给出最终答案，禁止再次重算或等待。只输出日期开头的中文比较结论，含两仓各自数量和差值，用阿拉伯数字。',
        team={
            "common_conditions": ["日期"],
            "steps": [
                {
                    "key": k,
                    "candidate": ref,
                    "allowed_tools": ["ask_user"] if k == "甲仓" else [],
                    "read_only": k == "乙仓",
                    "output_fields": ["数量"],
                }
                for k in ("甲仓", "乙仓")
            ],
        },
    )
    return sup | {"mode": "supervisor"}, expert | {"mode": "mention"}


def exercise(state, date, service):
    sup, expert = setup(state, service)
    user, db = state.user, state.admin
    root = submit(
        state,
        sup,
        "比较甲仓、乙仓在同日的库存，谁多几件？答复必须以实际盘点日期（YYYY-MM-DD）开头。",
    )["root_id"]
    for _ in range(3):
        run(state, claim(state, root), "waiting")
        if len(rows(state, root)) == 3:
            break
        action, reason = db.execute(
            "SELECT action,feedback FROM supervisor_decision ORDER BY decision_no DESC LIMIT 1"
        ).fetchone()
        emit("decision", action=action, reason=reason)
        assert action == "revise"
    assert len(rows(state, root)) == 3, db.execute(
        "SELECT action,feedback FROM supervisor_decision"
    ).fetchall()
    tasks = {
        k: i for k, i in db.execute("SELECT step_key,target_id FROM delegated_tools")
    }
    assert db.execute(
        "SELECT step_key,allowed_tools FROM delegated_tools ORDER BY target_id"
    ).fetchall() == [("甲仓", ["ask_user"]), ("乙仓", [])]
    emit(
        "policy",
        steps=db.execute(
            "SELECT step_key,allowed_tools,instruction FROM delegated_tools ORDER BY target_id"
        ).fetchall(),
    )
    a, b = claim(state, root), claim(state, root)
    assert tasks["甲仓"] == int(a.offer.message.task_id) and tasks["乙仓"] == int(
        b.offer.message.task_id
    )
    with ThreadPoolExecutor(2) as pool:
        wait = pool.submit(run, state, a, "waiting")
        run(state, b, "done")
        first = wait.result()
    assert [s for _, s in rows(state, root)] == ["ready", "waiting", "done"]
    run(state, claim(state, root), "waiting")
    assert not db.execute("SELECT FROM active_leases").fetchone()
    with restart(user) as q:
        assert q["task_id"] == a.offer.message.task_id
        other = submit(state, expert, "独立任务，请打个招呼。")["root_id"]
        run(state, claim(state, other), "done")
        reply = {
            k: q[k]
            for k in (
                "root_id",
                "revision_no",
                "task_id",
                "attempt_no",
                "question_id",
                "wait_version",
            )
        }
        write(
            user,
            f"tasks/{root}/replies",
            reply
            | {
                "command": "reply",
                "answer": "甲仓盘点日期确认是" + date + "。",
            },
        )
    last = run(state, claim(state, root), "done")
    assert last["task"] == first["task"] and first["pid"] != last["pid"]

    def evidence():
        return db.execute("""SELECT d.target_id,o.body FROM delegated_tools d JOIN expert_output o
        ON (d.scope_id,d.target_id)=(o.scope_id,o.task_id) WHERE o.final_request_id IS NOT NULL ORDER BY d.target_id""").fetchall()

    emit("reported", receipts=evidence())
    if date != DATE:
        for _ in range(3):
            run(state, claim(state, root), "waiting")
            if len(rows(state, root)) == 4:
                break
            emit(
                "decision",
                latest=db.execute(
                    "SELECT action,feedback FROM supervisor_decision ORDER BY decision_no DESC LIMIT 1"
                ).fetchone(),
            )
        assert db.execute(
            "SELECT basis_id,affected FROM supervisor_decision WHERE action='recompute'"
        ).fetchall() == [(tasks["甲仓"], [tasks["乙仓"]])]
        run(state, claim(state, root), "done")
    versions = evidence()
    assert len(versions) == (2 if date == DATE else 3)
    for (_, body), expected in zip(versions, [(date, 7), (DATE, 12), (date, 10)]):
        report = json.loads(body)
        assert (report["conditions"]["日期"], report["数量"]) == expected, versions
    try:
        run(state, claim(state, root), "done")
    except AssertionError:
        emit(
            "decision",
            latest=db.execute(
                "SELECT action,feedback FROM supervisor_decision ORDER BY decision_no DESC LIMIT 1"
            ).fetchone(),
        )
        raise
    (answer,) = db.execute(
        "SELECT body FROM expert_output JOIN supervisor_plan USING(scope_id,task_id) WHERE final_request_id IS NOT NULL"
    ).fetchall()
    compact = answer[0].replace(" ", "")
    assert date in compact and "甲" in compact and "乙" in compact and "7" in compact, (
        answer
    )
    assert (
        ("12" in compact.removeprefix(date) and "5" in compact)
        if date == DATE
        else ("10" in compact and "3" in compact)
    ), answer
    counts = db.execute(
        "SELECT task_id,count(*) FROM model_call GROUP BY task_id ORDER BY task_id"
    ).fetchall()
    assert dict(counts)[tasks["乙仓"]] == 1
    view = request(user, "tasks/" + root)
    assert view["state"] == "done" and view["answer"] == answer[0]
    assert {int(s["task_id"]) for s in view["sources"]} == {
        tasks["甲仓"],
        versions[-1][0],
    }
    assert view["final_result_ref"]["task_id"] == str(rows(state, root)[0][0])
    assert not view["unmet_requirements"]
    emit(
        "live_model",
        provider=service.provider,
        sources=[
            (x["key"], x["task_id"], x["ref"], x["version"]) for x in view["sources"]
        ],
        model=service.model,
        answer=answer[0],
        calls=counts,
        versions=versions,
        date=date,
        finals=1,
        status="PASS",
    )


if __name__ == "__main__":
    service = live_model()
    config = json.dumps([service.target])
    for date in ("2026-12-02", DATE):
        with members() as state, patch.dict(os.environ, AET_MODEL_TARGETS=config):
            exercise(state, date, service)
