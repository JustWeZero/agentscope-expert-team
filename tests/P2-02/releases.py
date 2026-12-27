"""Exercise the publication API from the author's session and run the original version."""

import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e/p1/personal"))
from scenario import BASE, emit, fixture, post, run, submit

from app.models.broker import Broker
from app.models.gateway import Gateway


def exercise(s):
    user = s.user

    def call(verb, path, body=None, etag=None, status=200):
        res = user.request(
            verb, path, json=body, headers={"If-Match": etag} if etag else {}
        )
        assert res.status_code == status, (
            path,
            res.status_code,
            res.headers.get("x-request-id"),
        )
        assert s.model.secret not in res.text and s.model.base not in res.text
        return res.json(), res.headers.get("etag")

    def create(**data):
        new = post(user, "agents", data, 201, headers={"Idempotency-Key": uuid4().hex})
        return "agents/" + new["id"]

    choices = call("GET", "agents")[0]["options"]
    (model,) = choices["models"]
    (mcp,) = [t for t in choices["tools"] if t["ref"].get("package_id")]
    first = create(
        kind="native",
        name="编号查询",
        model=model["ref"],
        instructions="使用第一版指令",
        tools=[mcp["ref"]],
        limits={"max_output_tokens": 96},
    )
    draft = first + "/draft"
    versions = first + "/releases"
    before, tag = call("GET", draft)
    assert before["revision"] == 1 and tag
    initial = len(s.model.book)
    view, _ = call("POST", first + "/preview", {}, tag)
    assert view["instructions"] == "使用第一版指令"
    assert not any(
        view["permissions"][k]
        for k in ("writable_objects", "external_targets", "recipients")
    )
    assert len(s.model.book) == initial and not s.numbers
    call("POST", versions, {"name": "首次"}, status=428)
    result, tag2 = call("POST", versions, {"name": "首次"}, tag)
    assert result["revision"] == 2 and tag2 != tag
    call("POST", versions, {"name": "重复"}, tag, 412)
    changed, tag3 = call(
        "PUT", draft, dict(result["content"], instructions="第二版指令"), tag2
    )
    call("POST", versions + "/1/restore", {}, tag2, 412)
    latest, tag4 = call("POST", versions, {"name": "改版"}, tag3)
    assert latest["revision"] == 4
    new, old = call("GET", versions)[0]["releases"]
    assert (
        old["available"]
        and new["available"]
        and old["resource_id"] == new["resource_id"]
    )
    assert old["content"] == before["content"] and new["content"] == changed["content"]
    assert [new["source_revision"], old["source_revision"]] == [3, 1]
    assert len(s.model.book) == initial and not s.numbers
    rid = int(old["resource_id"])
    (link,) = s.admin.execute(
        "SELECT binding_ref FROM model_binding WHERE resource_id=%s AND version=1",
        (rid,),
    ).fetchone()
    s.expert = SimpleNamespace(resource_id=rid, version=1, binding_ref=link)
    s.gateway = Gateway(Broker("live", []))
    run(s, submit(s, 1))
    assert len(s.model.book) == 2 and len(s.numbers) == 1
    for sent in s.model.book:
        assert (
            sent["body"]["messages"][0]["content"] == before["content"]["instructions"]
        )
        assert sent["body"]["max_tokens"] == 96
    assert call("GET", s.path)[0]["answer"] == s.numbers[0]
    emit(
        "old_release", revision=1, version=1, model_calls=2, tool_calls=1, max_tokens=96
    )
    restored, tag5 = call("POST", versions + "/1/restore", {}, tag4)
    assert (
        restored["revision"] == 5
        and restored["content"] == before["content"]
        and tag5 != tag4
    )
    candidate_ref = {"origin": "personal", "id": first.split("/")[-1], "version": 1}
    leader = create(
        kind="supervisor",
        name="查询主管",
        model=model["ref"],
        candidates=[candidate_ref],
    )
    _, etag = call("GET", leader + "/draft")
    call("POST", leader + "/releases", {"name": "候选固定"}, etag)
    remote = create(
        kind="external", name="外部编号", connection=choices["connections"][0]["ref"]
    )
    _, etag = call("GET", remote + "/draft")
    call("POST", remote + "/releases", {"name": "只读"}, etag)
    (entry,) = call("GET", remote + "/releases")[0]["releases"]
    assert entry["available"] and entry["resource_id"] is None
    for _ in range(2):
        call("POST", versions + "/1/disable", {})
    new, old = call("GET", versions)[0]["releases"]
    assert new["available"] and not old["available"] and old["status"] == "disabled"
    assert not call("GET", leader + "/releases")[0]["releases"][0]["available"]
    call(
        "PATCH", BASE + "/" + s.active["package_id"], {"revision": 2, "enabled": False}
    )
    for path in (versions, remote + "/releases"):
        assert not any(row["available"] for row in call("GET", path)[0]["releases"])
    call("POST", versions, {"name": "依赖失效"}, tag5, 409)
    assert call("GET", draft)[1] == tag5
    assert len(s.model.book) == 2 and len(s.numbers) == 1
    emit(
        "versions",
        preview_posts=0,
        versions=[1, 2],
        stale=412,
        restored=5,
        disabled=1,
        affected=["native", "supervisor", "external"],
        blocked_publish=409,
    )


if __name__ == "__main__":
    with fixture() as state:
        exercise(state)
    emit("PASS")
