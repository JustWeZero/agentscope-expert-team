"""Two published experts resolve the same immutable input through native file tools."""

import asyncio
import base64
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import psycopg
from leases import claim, sibling
from versions import chat, emit, environment, lab, request

from app.sandbox import Handle, _owner
from app.scheduler import queue
from app.tools import managed
from app.team.permissions import freeze
from contracts.agents import ResourceRef, TeamStep

TEXT = "正文占位\r\n附表占位\r\n相同\r\n相同\r\n" + "甲" * 5200 + "指定尾段\r\n"
TOOLS = ("file_list", "file_search", "file_read", "file_edit")
LABELS = ("正文", "附表")


def editor(user, model, name):
    draft = request(
        user,
        "agents",
        {
            "name": name + "员",
            "kind": "native",
            "instructions": "revise-" + name,
            "model": model,
            "tools": [{"name": n} for n in TOOLS],
        },
        201,
        **{"Idempotency-Key": uuid4().hex},
    )
    target = "agents/" + draft["id"]
    tag = user.get(target + "/draft").raise_for_status().headers["etag"]
    request(user, target + "/releases", {"name": "初版"}, **{"If-Match": tag})
    (item,) = request(user, target + "/releases")["releases"]
    return {"resource_id": str(item["resource_id"]), "version": 1}


def prepare(state):
    user = state.user
    state.model.model = "edit-chat"
    model = chat.publish_model(user, state.model, "models", "chat", False)
    first, second = (editor(user, model, name) for name in LABELS)
    doc = request(
        user,
        chat.ATTACH,
        first
        | {
            "name": "报告.txt",
            "mime": "text/plain",
            "content": base64.b64encode(TEXT.encode()).decode(),
        },
        201,
    )
    command = chat.command(
        user,
        first
        | {
            "mode": "chat",
            "draft_id": doc["draft_id"],
            "attachments": [{"file_id": doc["file_id"], "version": doc["version"]}],
        },
        "按各自职责补齐报告。",
    )
    root = request(user, "tasks", command, **{"Idempotency-Key": uuid4().hex})[
        "root_id"
    ]
    sibling(state, root, second)
    with state.admin.transaction():
        sid, rev, conversation, parent, child = state.admin.execute(
            """SELECT r.scope_id,r.revision_no,r.conversation_id,min(t.task_id),max(t.task_id)
               FROM root_task r JOIN task t USING(scope_id,root_id,revision_no)
               WHERE r.root_id=%s GROUP BY 1,2,3""",
            (int(root),),
        ).fetchone()
        instance = state.admin.execute(
            """INSERT INTO chat_instance(scope_id,conversation_id,resource_id,version)
               VALUES (%s,%s,%s,1) RETURNING instance_id""",
            (sid, conversation, int(second["resource_id"])),
        ).fetchone()[0]
        state.admin.execute(
            "INSERT INTO task_instance VALUES (%s,%s,%s)", (sid, child, instance)
        )
        state.admin.execute(
            "INSERT INTO task_edge VALUES (%s,%s,%s,%s,%s,'delegate')",
            (sid, int(root), rev, parent, child),
        )
        state.admin.execute("SELECT set_config('app.scope_id',%s,true)", (str(sid),))
        agent = state.admin.execute(
            "SELECT agent_id FROM agent_publication WHERE scope_id=%s AND resource_id=%s AND version=1",
            (sid, int(second["resource_id"])),
        ).fetchone()[0]
        step = TeamStep(
            key="附表",
            candidate=ResourceRef(origin="personal", id=str(agent), version=1),
        )
        freeze(state.admin, sid, child, step, instruction="更新附表。")
    state.model_ref = model
    state.model.book.clear()
    return root


def instruction(body):
    frames = body["messages"]
    (label,) = [label for label in LABELS if "revise-" + label in str(frames[0])]
    if label == "附表":
        assert frames[1]["content"] == "更新附表。"
        assert "按各自职责" not in str(frames) and "正文占位" not in str(frames[:2])
    results = [json.loads(m["content"]) for m in frames if m["role"] == "tool"]
    assert {t["function"]["name"] for t in body["tools"]} == set(TOOLS)
    if not results:
        return label, "file_list", {}
    (file,) = results[0]["files"]
    assert file["version"] == 1 and file["path"].endswith("/v1")
    pin = {k: file[k] for k in ("path", "sha256")}
    if len(results) == 1:
        return label, "file_search", pin | {"query": "相同"}
    assert results[1]["matches"] == [3, 4]
    line = LABELS.index(label) + 1
    if len(results) == 2:
        return label, "file_read", pin | {"start": line, "lines": 1}
    assert results[2]["text"] == label + "占位\r\n" and results[2]["has_more"]
    if len(results) == 3:
        return label, "file_read", pin | {"start": 5, "lines": 1}
    assert results[3]["truncated"] and "指定尾段" not in results[3]["value"]
    if len(results) == 4:
        return (
            label,
            "file_edit",
            pin | {"line": 3, "before": "相同", "after": "不要替换"},
        )
    assert results[4]["reason"] == "line_mismatch"
    if len(results) == 5:
        return (
            label,
            "file_edit",
            pin | {"line": line, "before": label + "占位", "after": label + "完成"},
        )
    assert len(results) == 6
    return label, None, results[-1]


def controlled(state):
    original = lab.Handler.reply
    state.outputs = {}
    state.ack = Barrier(2, timeout=35)

    def reply(self):
        if self.path == "/tokenize":
            return original(self)
        assert self.authorized() and self.path == "/v1/chat/completions"
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["model"] == self.server.model
        label, name, args = instruction(body)
        rid = uuid4().hex
        self.server.book.append({"provider": rid, "agent": label, "action": name})
        if name:
            call = {
                "name": name,
                "arguments": json.dumps(args, ensure_ascii=False),
                "call_id": "call_" + rid,
            }
        else:
            state.outputs[label] = args
            state.ack.wait()
            call = None
        self.send_response(200)
        self.send_header("X-Request-ID", rid)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        lab.original_chat(
            self, "gen_" + rid, "核对中" if name else "已核对", call, True
        )

    return reply


class ReceiptsVerified(Exception):
    """Stop before finalizing a root: that belongs to the multi-agent planner."""


def execute(state, ticket):
    with (
        psycopg.connect(state.dsn, autocommit=True) as db,
        lab.integration.agent_process(db, ticket) as guest,
    ):
        original = guest.call
        grant = queue.check(db, ticket.holder, ticket)
        assert grant
        handle = Handle(
            owner=_owner(ticket, grant),
            holder=ticket.holder,
            epoch=ticket.offer.lease_epoch,
            allocation=uuid4(),
        ).model_dump(mode="json")

        def adapter(op, **kwargs):
            if op == "open":
                _, metadata = original(op, **kwargs)
                return handle, metadata
            if "handle" in kwargs:
                assert kwargs["handle"] == handle
                kwargs["handle"] = "fixture"
            if op == "files":
                assert kwargs["operation"] == "list"
                return {"files": []}
            if op == "complete" and kwargs.get("tool_calls") == []:
                assert len(state.outputs) == 2
                original(op, **kwargs)
                raise ReceiptsVerified
            return original(op, **kwargs)

        with patch.object(guest, "call", adapter):
            try:
                return asyncio.run(
                    lab.runner.execute(
                        guest,
                        db,
                        state.gateway,
                        state.store,
                        ticket,
                        limits={"max_steps": 16},
                    )
                )
            except ReceiptsVerified:
                return "verified"


def exercise(state):
    holders = [lab.dual.slot(state.admin) for _ in range(2)]
    root = prepare(state)
    tickets = [claim(state, holder) for holder in holders]
    assert len({t.offer.message.task_id for t in tickets}) == 2
    assert all(t.offer.message.root_id == root for t in tickets)
    edit = managed._edit
    dispatch = managed.dispatch
    writes = Barrier(2, timeout=35)
    replays = []

    def replay(turn, scope, pending, action, args):
        result = dispatch(turn, scope, pending, action, args)
        if action == "file_edit" and result.get("version"):
            assert dispatch(turn, scope, pending, action, args) == result
            replays.append(pending.id)
        return result

    def race(text, args):
        new = edit(text, args)
        if new is not None:
            writes.wait()
        return new

    with (
        patch.object(lab.Handler, "reply", controlled(state)),
        patch.object(managed, "_edit", race),
        patch.object(managed, "dispatch", replay),
        ThreadPoolExecutor(2) as team,
    ):
        statuses = list(team.map(lambda ticket: execute(state, ticket), tickets))
    emit(
        "runs",
        outcomes=statuses,
        posts=len(state.model.book),
        tools=state.model.book and [r["action"] for r in state.model.book],
    )
    assert len(state.model.book) == 14
    assert len(set(replays)) == 2
    assert statuses == ["verified", "verified"]
    assert {v["status"] for v in state.outputs.values()} == {"published", "conflict"}
    (current,) = request(state.user, "files?root_id=" + root)["items"]
    assert current["version"] == 2 and current["conflicts"] == 1
    path = "files/" + root + "/" + current["file_id"]
    detail = request(state.user, path)
    assert len(detail["versions"]) == 3
    assert {v["author"] for v in detail["versions"][:2]} == {"正文员", "附表员"}
    for label, result in state.outputs.items():
        assert result["latest_version"] == 2
        assert result["version"] == (2 if result["status"] == "published" else 3)
        actual = (
            state.user.get(path + f"/{result['version']}/download")
            .raise_for_status()
            .text
        )
        assert actual == TEXT.replace(label + "占位", label + "完成")
    assert state.user.get(path + "/1/download").text == TEXT
    recipients = detail["versions"][-1]["recipients"]
    assert set(recipients) == {
        name + "员" + suffix for name in LABELS for suffix in ("", "的绑定模型")
    }
    emit(
        "server_race",
        published=1,
        conflict=1,
        latest=2,
        original_unchanged=True,
        ambiguous_rejected=2,
        sealed_replays=len(replays),
        recipients=recipients,
    )
    combined = TEXT.replace("占位", "完成")
    merge = request(
        state.user, path, {"expected_version": 2, "merge_version": 3, "text": combined}
    )
    assert merge["version"] == 4 and merge["status"] == "published"
    assert state.user.get(path + "/4/download").text == combined
    assert request(state.user, path)["conflicts"] == 0
    emit("merged", version=4, required=["正文完成", "附表完成"], conflicts=0)
    links = []
    for tid, ref, version in state.admin.execute(
        """SELECT task_id,ref,tool_result.version FROM tool_result JOIN task USING(scope_id,task_id)
           WHERE root_id=%s AND name='file_read' AND content IS NOT NULL""",
        (int(root),),
    ):
        url = f"tasks/{root}/results/{ref}?task_id={tid}&attempt_no=1&revision_no=1&version={version}&offset=-180"
        tail = request(state.user, url)
        assert not tail["has_more"] and "指定尾段" in tail["text"]
        links.append(url)
    assert len(links) == 2
    model = state.model_ref
    request(
        state.user, "models/" + model["id"] + "/disable", {"version": model["version"]}
    )
    for link in links:
        request(state.user, link, status=404)
    for i in (1, 2, 3, 4):
        request(state.user, path + f"/{i}/download", status=404)
    emit("segments", links=2, offset=-180, revoked_segments=404, revoked_downloads=4)


if __name__ == "__main__":
    with environment() as state:
        exercise(state)
    emit("PASS")
