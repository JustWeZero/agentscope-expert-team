"""P6-06 / X27-01. Controlled model, live task queue, file store and HTTP APIs."""

import json
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[4]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P3-07"), str(ROOT / "tests/P3-08")]
from flow import actor
from scenario07 import drive, lab, members, once, reply, request, rows, write
from scopes import API, publish, target

from app.sandbox import Handle
from app.storage import scoped
from app.team.replan import assess
from app.tools import work_files

DOC = "审校规则.txt"
R1 = "审校规则 R1。投稿期限为三天，复核期限为五天。"
R2 = "审校规则 R2。投稿期限为四天，复核期限为七天。"
INCOMPLETE = "审校规则 R2。投稿期限为四天，复核条款缺页。"
UNKNOWN = "审校规则 无修订标识。投稿期限为两天，复核期限为六天。"
KEYS = ["投稿", "复核"]
PRIVATE = "逐条检查修订标识，禁止推测。"


def record(event, **details):
    print(json.dumps(dict(event=event, **details), ensure_ascii=False), flush=True)


def setup(s):
    lab.dual.slot(s.admin)
    assert request(s.owner, API)["manage"] and not request(s.user, API)["manage"]

    def release(name, **spec):
        body = dict(name=name, model=s.model_ref, instructions=PRIVATE, **spec)
        aid = write(s.owner, API, body, 201)["id"]
        publish(s.owner, aid, "审校初版")
        request(s.user, f"{API}/{aid}/draft", status=403)
        assert target(s.user, aid)["resource_id"] != target(s.owner, aid)["resource_id"]
        return {"origin": "shared", "id": aid, "version": 1}

    s.refs = [
        release(
            k + "编辑",
            kind="native",
            tools=[{"name": "ask_user"}, {"name": "file_read"}],
        )
        for k in KEYS
    ]
    steps = [
        {
            "key": k,
            "candidate": r,
            "output_fields": ["时限"],
            "required_files": [{"name": DOC, "must_contain": ["审校规则"]}],
        }
        for k, r in zip(KEYS, s.refs)
    ]
    sup = release(
        "稿件审校主管",
        kind="supervisor",
        candidates=s.refs,
        team={"steps": steps, "common_conditions": ["修订版"]},
    )
    s.selection = dict(mode="supervisor", **target(s.user, sup["id"]))
    assert PRIVATE not in str(request(s.user, "chat/targets"))
    assert not s.model.book
    record(
        "published", definitions=[*s.refs, sup], private_draft=403, member_specific=True
    )


dispatch = work_files.dispatch


def with_handle(turn, scope, snapshot, pool, handle, action, args):
    # As in P3-10, provide the allocation omitted by the in-process worker.
    value = Handle(
        owner=snapshot.owner,
        holder=turn.holder,
        epoch=str(turn.epoch),
        allocation=uuid4(),
    )
    return dispatch(
        turn, scope, snapshot, pool, value.model_dump(mode="json"), action, args
    )


def scenario(s, case):
    user = s.user
    preview = request(user, "chat/preview", s.selection)
    msg = "核对《审校规则》中的投稿、复核期限。先确认投稿所用修订版，无法对齐就列出差异和缺项。"
    receipt = write(
        user,
        "tasks",
        dict(
            **s.selection,
            command="submit",
            message=msg,
            fingerprint=preview["fingerprint"],
        ),
    )
    root = receipt["root_id"]
    path = "tasks/" + root
    file = write(
        user, "files/" + root, {"name": DOC, "mime": "text/plain", "text": R1}, 201
    )
    fid = file["file_id"]
    doc = f"files/{root}/{fid}"
    counts = Counter()

    def run(answer, outcome="done", **kwargs):
        ticket = drive(s, root, answer, outcome, **kwargs)
        tid = int(ticket.task_id)
        counts[tid] += len(s.model.book)
        assert s.model.secret not in str(s.model.book)
        record(
            "turn", case=case, task=tid, generated=len(s.model.book), outcome=outcome
        )
        return tid

    def read(tid, key, version, text, epoch=1):
        pin = {
            "path": f"managed/{fid}/v{version}",
            "sha256": sha256(text.encode()).hexdigest(),
            "start": 1,
            "lines": 1,
        }
        revision = text.split("。")[0].split()[-1]
        conditions = {} if text == UNKNOWN else {"修订版": revision}
        value = text.split(key + "期限为")[1][:2]
        answer = {"conditions": conditions, "时限": value}
        with patch.object(work_files, "dispatch", with_handle):
            assert run(answer, tools=[("file_read", pin)], epoch=epoch) == tid
        assert text in str(s.model.book[-1]["messages"]), s.model.book[-1]["messages"][
            -1
        ]
        return answer

    steps = [
        {
            "key": k,
            "candidate": r,
            "instruction": "读取文件并报告" + k + "期限及修订版",
            "inputs": {"修订版": "R1"},
        }
        for k, r in zip(KEYS, s.refs)
    ]
    parent = run(
        dict(action="delegate", **steps[0], additional_steps=steps[1:]), "waiting"
    )
    (_, _), (a, _), (b, _) = rows(s, root)
    assert (
        run(
            "待确认",
            "waiting",
            tools=[("ask_user", {"question": "请确认投稿所依据的修订版。"})],
        )
        == a
    )
    old = read(b, KEYS[1], 1, R1)
    assert run({"action": "wait"}, "waiting", epoch=2) == parent
    (q,) = request(user, path)["questions"]
    assert int(q["task_id"]) == a
    text = {"same": R1, "changed": R2, "unknown": UNKNOWN, "conflict": INCOMPLETE}[case]
    version = 1 if text == R1 else 2
    if version == 2:
        assert write(user, doc, {"expected_version": 1, "text": text})["version"] == 2
    response = reply(
        q,
        {
            R1: "采用 R1",
            R2: "请查阅新上传的 R2",
            INCOMPLETE: "只有投稿条款修订为 R2，缺失复核页，保留各自版本",
            UNKNOWN: "新版无标识，无法确认修订版",
        }[text],
    )
    token = once()
    assert write(user, path + "/replies", response, key=token) == write(
        user, path + "/replies", response, key=token
    )
    write(user, path + "/replies", response, 409)
    first = read(a, KEYS[0], version, text, 2)
    assert response["answer"] in str(s.model.book[0]["messages"])
    record("resumed", case=case, root=root, first=first, old=old, counts=counts)
    (sid,) = s.admin.execute(
        "SELECT scope_id FROM task WHERE task_id=%s", (parent,)
    ).fetchone()
    with scoped(s.db, actor(s, sid)) as db:
        impact = assess(
            db,
            sid,
            int(root),
            1,
            conditions=first["conditions"] if case == "changed" else None,
        )
    assert impact.affected == ({b} if case == "changed" else set()), impact
    assert (
        impact.clarify
        == {"same": set(), "unknown": {a}, "conflict": {a, b}, "changed": set()}[case]
    ), impact
    assert impact.reusable == {a, b} - impact.affected - impact.clarify
    assert impact.conditions[a]["修订版"] == first["conditions"].get("修订版")
    assert impact.conditions[b] == {"修订版": "R1"}
    record(
        "impact",
        case=case,
        observed=impact.conditions,
        clarify=sorted(impact.clarify),
        affected=sorted(impact.affected),
        reusable=sorted(impact.reusable),
    )
    finish = 3
    current = b
    second = old
    if case == "changed":
        decision = {
            "action": "recompute",
            "basis": {"task_id": str(a), "attempt_no": 1},
            "reason": "按投稿实际修订版对齐复核期限",
        }
        run(decision, "waiting", epoch=3)
        current = rows(s, root)[-1][0]
        assert current != b
        second = read(current, KEYS[1], version, text)
        finish += 1
    if case in ("unknown", "conflict"):
        run("两项来自同一修订版，结论成立。", "waiting", epoch=finish)
        run({"action": "partial"}, epoch=finish + 1)
    else:
        conclusion = (
            "按"
            + first["conditions"]["修订版"]
            + "，投稿期限为"
            + first["时限"]
            + "，复核期限为"
            + second["时限"]
            + "。"
        )
        run(conclusion, epoch=finish)
    view = request(user, path)
    record(
        "delivery",
        case=case,
        state=view["state"],
        answer=view["answer"],
        sources=view["sources"],
        final=view["final_result_ref"],
        gaps=view["unmet_requirements"],
    )

    check_delivery(view, case, first, second, s.model.book[-1]["messages"])
    expected = {
        a: (KEYS[0], version, first),
        current: (KEYS[1], version if case == "changed" else 1, second),
    }
    check_sources(s, view, root, fid, version, text, expected)
    check_calls(s, case, root, parent, a, b, current, counts)


def check_delivery(view, case, first, second, messages):
    complete = case in ("same", "changed")
    assert view["state"] == ("done" if complete else "partial")
    assert view["partial"] == (not complete) and not view["failed"]
    assert len(view["sources"]) == 2 and view["final_result_ref"] in view["sources"]
    assert "两项来自同一修订版，结论成立。" not in str(view)
    if complete:
        expected = {
            "same": "按R1，投稿期限为三天，复核期限为五天。",
            "changed": "按R2，投稿期限为四天，复核期限为七天。",
        }
        assert view["answer"] == expected[case] and not view["unmet_requirements"]
        assert all(v["时限"] in str(messages) for v in (first, second))
    else:
        assert view["answer"] is None
        gaps = str(view["unmet_requirements"])
        assert all(
            t in gaps
            for t in (
                "修订版",
                "复核",
                "R1",
                "投稿",
                "未知" if case == "unknown" else "R2",
            )
        )


def check_sources(s, view, root, fid, version, text, expected):
    user = s.user
    path, doc = "tasks/" + root, f"files/{root}/{fid}"
    items = request(user, path + "/results")["items"]
    assert {int(p["task_id"]) for p in view["sources"]} == set(expected)
    assert s.owner.get(path).status_code == 404
    assert s.owner.get(doc + "/1/preview").status_code == 404
    assert s.owner.get(doc + "/1/download").status_code == 404
    write(s.owner, doc, {"expected_version": version, "text": "越权修改"}, 404)
    for pin in view["sources"]:
        key, ver, answer = expected[int(pin["task_id"])]
        assert (
            pin["key"] == key
            and pin["version"] == pin["attempt_no"] == pin["revision_no"] == 1
        )
        assert pin["root_id"] == root
        assert pin["files"] == [{"file_id": fid, "version": ver, "name": DOC}]
        (item,) = [
            i
            for i in items
            if i["artifact_id"] == pin["ref"] and i["version"] == pin["version"]
        ]
        assert item["task_id"] == pin["task_id"] and item["files"] == pin["files"]
        url = f"{path}/results/{pin['ref']}/{pin['version']}/content"
        actual = json.loads(user.get(url).raise_for_status().text)
        assert actual == answer
        assert s.owner.get(url).status_code == 404
        original = user.get(f"{doc}/{ver}/download").raise_for_status().text
        assert original == (R1 if ver == 1 else text)
        assert key + "期限为" + actual["时限"] in original
        assert actual["conditions"].get("修订版", "无修订标识") in original
    assert user.get(doc + "/1/download").raise_for_status().text == R1


def check_calls(s, case, root, parent, a, b, current, counts):
    if case == "changed":
        assert s.admin.execute(
            "SELECT basis_id,basis_attempt,affected FROM supervisor_decision WHERE task_id=%s AND action='recompute'",
            (parent,),
        ).fetchall() == [(a, 1, [b])]
        assert s.admin.execute(
            "SELECT replaces,replaced_attempt,inputs FROM delegation_step WHERE task_id=%s",
            (current,),
        ).fetchone() == (b, 1, {"修订版": "R2"})
    calls = dict(
        s.admin.execute(
            "SELECT task_id,count(*) FROM model_call JOIN task t USING(scope_id,task_id) WHERE t.root_id=%s GROUP BY task_id",
            (int(root),),
        ).fetchall()
    )
    expected_calls = {parent: 3 if case == "same" else 4, a: 3, b: 2}
    if case == "changed":
        expected_calls[current] = 2
    assert counts == calls == expected_calls, (counts, calls, expected_calls)
    assert len(rows(s, root)) == len(expected_calls)
    record(
        "verified",
        case=case,
        root=root,
        calls=calls,
        chat_posts=dict(counts),
        total=sum(calls.values()),
        other_member=404,
        status="PASS",
    )


if __name__ == "__main__":
    with members() as state:
        setup(state)
        for case in sys.argv[1:] or ["same", "changed", "unknown", "conflict"]:
            scenario(state, case)
