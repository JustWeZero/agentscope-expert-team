"""Verify personal memory with the same shared definition and separate member runtimes."""

import sys
from pathlib import Path
from time import perf_counter
from statistics import median
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "P2-14/server"))
from scopes import (
    API,
    chat,
    draft,
    emit,
    lab,
    members,
    once,
    publish,
    request,
    target,
    write,
)

TOOLS = ("remember", "recall", "history", "instance_history", "search_memory")


def create(state, name, tools=TOOLS):
    uid = write(
        state.owner,
        API,
        dict(
            name=name,
            kind="native",
            model=state.model_ref,
            tools=[dict(name=n) for n in tools],
        ),
        201,
    )["id"]
    publish(state.owner, uid, "第一版")
    return uid


def run(state, user, aid, question, answer, previous=None, version=1, attach=False):
    selection = target(user, aid, version)
    selection = chat.attach(user, selection) if attach else selection | {"mode": "chat"}
    if previous:
        selection["conversation_id"] = previous["conversation_id"]

    def respond(self, generation, _text, _call, stream):
        assert self.authorized()
        lab.original_chat(self, generation, answer, None, stream)

    with (
        patch.object(state, "user", user),
        patch.object(chat, "ANSWER", answer),
        patch.object(lab.Handler, "chat", respond),
    ):
        return chat.run(state, chat.command(user, selection, question))


def path(receipt):
    return "tasks/" + receipt["root_id"] + "/memory"


def exercise(state, browser_tag=None):
    owner, one, two = state.owner, state.user, state.third
    request(two, "auth/register", state.accounts["third"], 201)
    request(two, "auth/workspace", {"workspace_id": state.public})
    aid = create(state, "资料整理")
    a = run(state, one, aid, "只在甲实例出现的标记", "原始月报", attach=True)
    b = run(state, one, aid, "乙实例第一问", "乙第一行")
    c = run(state, one, aid, "继续乙实例", "乙第二行", b)
    old, current = path(a), path(c)
    assert (
        request(one, old + "/access")["instance_id"]
        != request(one, current + "/access")["instance_id"]
    )
    data = {"key": "unit", "value": "千元", "expected_version": 0}
    replay = once()
    assert (
        write(one, old, data, key=replay)
        == write(one, old, data, key=replay)
        == {"version": 1}
    )
    write(one, old, data | {"value": "亿元"}, 409, key=replay)
    update = {"key": "unit", "value": "万元", "expected_version": 1}
    assert write(one, current, update) == {"version": 2}
    write(one, current, update, 409)
    (source,) = request(one, old.removesuffix("memory") + "results")["items"]
    convert = {
        "key": "report",
        "expected_version": 0,
        "source": {"artifact_id": source["artifact_id"], "version": 1},
    }
    write(one, current, convert, 404)
    write(one, old, convert)
    write(one, current, {"key": "report", "value": "月报已校对", "expected_version": 1})
    results = request(one, current + "?q=月报")["items"]
    assert len(results) == 1 and results[0]["source"]["root_id"] == a["root_id"]
    samples = []
    for _ in range(5):
        t = perf_counter()
        page = request(one, current + "?limit=1")
        samples.append(round(1000 * (perf_counter() - t), 2))
        assert len(page["items"]) == 1 and page["next"] == "report"
        more = request(one, current + "?limit=1&after=" + page["next"])
        assert (
            len(more["items"]) == 1
            and more["items"][0]["value"] == "万元"
            and not more["next"]
        )
    request(one, current + "?limit=51", status=422)
    first = request(one, current + "/history?limit=1")
    assert len(first["items"]) == 1 and first["items"][0]["answer"] == "乙第二行"
    rest = request(one, current + "/history?limit=1&before=" + first["next"])
    assert (
        len(rest["items"]) == 1
        and rest["items"][0]["answer"] == "乙第一行"
        and not rest["next"]
    )
    assert "甲实例" not in str([first, rest, state.model.book[-1]["body"]])
    emit(
        "pages",
        page_size=1,
        memory_pages=2,
        history_pages=2,
        samples_ms=samples,
        median_ms=median(samples),
    )
    if browser_tag:
        from memory_panel import verify

        verify(state, c, browser_tag)
    request(two, current, status=404)
    request(two, current + "/history", status=404)
    new_member = run(state, two, aid, "另一位成员", "其他答复", attach=True)
    other = path(new_member)
    for actor, mine, theirs in ((one, a, new_member), (two, new_member, a)):
        assert len(request(actor, "files?root_id=" + mine["root_id"])["items"]) == 2
        request(actor, "files?root_id=" + theirs["root_id"], status=404)
    assert not request(two, other)["items"]
    other_role = path(
        run(state, one, create(state, "另一角色"), "另一角色", "角色切换")
    )
    assert not request(one, other_role)["items"]
    restricted = path(
        run(state, one, create(state, "无授权", ()), "只对话", "普通回答")
    )
    for link in (restricted, restricted + "/history"):
        request(one, link, status=403)
    write(one, restricted, data, 403)
    emit("authority", other_member=404, other_role=0, unbound=403)
    version, tag = draft(owner, aid)
    write(
        owner,
        f"{API}/{aid}/draft",
        version["content"] | {"instructions": "第二版"},
        method="PUT",
        tag=tag,
    )
    publish(owner, aid, "第二版")
    d = path(run(state, one, aid, "新版", "第二版运行", version=2))
    assert len(request(one, d)["items"]) == (3 if browser_tag else 2)
    write(owner, f"{API}/{aid}/releases/1/disable", {})
    request(one, current, status=404)
    request(one, old + "/history", status=404)
    (keep,) = request(one, d)["items"]
    assert keep["key"] == "unit"
    write(one, d, {"key": "report", "value": "不得覆盖", "expected_version": 2}, 409)
    emit("source", version=1, visible_after_disable=0, manual=keep["key"])
    assert request(two, "tasks/" + new_member["root_id"])["answer"] == "其他答复"
    assert request(two, "usage")["total"]["calls"] == 1
    assert request(one, "usage")["total"]["calls"] == 6
    assert request(one, "usage?account=trial")["total"]["calls"] == 0
    request(two, "usage/shared", status=403)
    report = request(owner, "usage/shared")
    assert report["total"]["calls"] == 7
    (model,) = report["items"]
    endpoint = (
        f"usage/shared/requests?asset_id={model['asset_id']}&version={model['version']}"
    )
    requests = request(owner, endpoint)["items"]
    assert (
        len(requests)
        == len(state.model.book)
        == len({r["request_id"] for r in requests})
        == 7
    )
    assert len({row["principal_id"] for row in requests}) == 2
    assert {r["provider_request_id"] for r in requests} == {
        call["provider"] for call in state.model.book
    }
    for row in requests:
        assert not {
            "root_id",
            "task_id",
            "conversation_id",
            "answer",
            "message",
            "instructions",
        } & set(row)
    emit(
        "workspace_accounting",
        scopes=2,
        member_calls=[6, 1],
        assets=1,
        requests=7,
        after_revoke_history=True,
        files_per_caller=2,
    )


if __name__ == "__main__":
    with members() as state:
        exercise(state, *sys.argv[1:])
    emit("PASS")
