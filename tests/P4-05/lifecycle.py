"""Run direct mentions, reconcile the original A2A handle and download a split artifact."""

import base64
import json
import logging
import os
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from live_supervisor import DAY, Remote, command, connect, members, peer, pick, request, submit
from entries import execute, lab

REV = {"revision_no": 1}
FILE = b"inventory: 19\n"


def start(state, service, target, case):
    remote = Remote(case)
    first = {"task": remote.task("WORKING")}
    task_path = "/agent/tasks/" + remote.ids["taskId"]

    def fragment(chunk, last):
        part = dict(filename="stock.txt", mediaType="text/plain", raw=base64.b64encode(chunk).decode())
        return {"artifactUpdate": dict(**remote.ids, append=last, lastChunk=last,
                                       artifact=dict(artifactId="inventory", parts=[part]))}

    def respond(path, payload):
        if path == "/agent/message:stream":
            if case == "artifact":
                return [first, fragment(FILE[:5], False), fragment(FILE[5:], True),
                        {"statusUpdate": dict(**remote.ids, status={"state": "TASK_STATE_COMPLETED"})}]
            return [first]
        if path == task_path + ":subscribe":
            return [{"task": remote.task("COMPLETED") | {"contextId": "wrong"}}]
        if path == task_path + ":cancel":
            return remote.task("CANCELED")
        assert path == task_path
        return remote.task("WORKING")

    service.respond = respond
    service.calls.clear()
    _, receipt = submit(state.user, target, json.dumps({"date": DAY}))
    execute(state, receipt, "done" if case == "artifact" else "tool_unknown")
    root = receipt["root_id"]
    task = request(state.user, "tasks/" + root)
    if case == "artifact":
        result = json.loads(task["answer"])
        assert result["attachments"][0]["sha256"] == sha256(FILE).hexdigest()
        op = request(state.user, f"tasks/{root}/operations/{result['operation_id']}")
    else:
        op, = task["verification"]
    assert op["observation"] == ("succeeded" if case == "artifact" else "accepted"), op
    path = f"tasks/{root}/operations/{op['operation_id']}"
    context = request(state.user, path + "/context")
    assert context["protocol"] == "A2A" and context["sources"] == {"date": "message"}
    assert (context["remote_task"], context["remote_context"]) == tuple(remote.ids.values())
    assert context["credential_version"] == 1 and context["conversation_id"] == receipt["conversation_id"]
    request(state.owner, path + "/context", status=404)
    return remote, path, op, context


def evidence(service, remote, path, *actions, **result):
    calls = [method + " " + route for method, route, _, _ in service.calls if route != "/card"]
    assert all(auth == (route != "/card") for _, route, _, auth in service.calls)
    expected = ["POST /agent/message:stream"]
    endpoint = "/agent/tasks/" + remote.ids["taskId"]
    if remote.case != "artifact":
        expected.append("POST " + endpoint + ":subscribe")
    expected.extend("GET " + endpoint if act == "get" else "POST " + endpoint + ":cancel" for act in actions)
    assert calls == expected, calls
    message, = [body["message"] for _, url, body, _ in service.calls if url == "/agent/message:stream"]
    assert json.loads(message["parts"][0]["text"]) == {"date": DAY}
    assert service.token not in str(service.calls)
    return dict(case=remote.case, operation=path, **remote.ids, messageId=message["messageId"],
                peer=calls, authorized=True, **result)


def stop(state, service, target):
    remote, path, op, _ = start(state, service, target, "stop")
    user = state.user
    request(state.owner, path + "/verify", REV, 404)
    request(user, path + "/verify", {"revision_no": 2}, 409)
    assert request(user, path + "/verify", REV)["observation"] == "accepted"
    assert request(user, path + "/context")["actions"] == ["stop"]
    result = request(user, path + "/remote-stop", REV)
    assert result == dict(requested=True, operation_id=op["operation_id"])
    assert request(user, path)["observation"] == "remote_cancelled"
    request(user, path + "/remote-stop", REV, 409)
    return evidence(service, remote, path, "get", "cancel", states=["accepted", "remote_cancelled"],
                    repeat_stop=409, cross_member=404, stale_revision=409)


def deleted(state, service, target):
    remote, path, op, context = start(state, service, target, "deleted")
    user, db = state.user, state.admin
    assert user.delete("conversations/" + context["conversation_id"]).status_code == 204
    request(user, path + "/verify", REV, 404)
    db.execute("CREATE ROLE aet_acceptor")
    verifier = lab.dual.web["role"](db, state.dsn, "aet_verifier", "operation_grants.sql")

    def check(*args, code=0):
        run = subprocess.run([sys.executable, "-B", "-m", "app.connectors.operations", *args],
                             env=dict(os.environ, VERIFIER_DATABASE_URL=verifier),
                             capture_output=True, text=True, timeout=30)
        assert service.token not in run.stdout + run.stderr
        assert run.returncode == code, (run.returncode, run.stdout, run.stderr[-300:])
        return run.stdout.strip()

    dest = check()
    args = [op["query_ref"], "--database", dest]
    service.respond = lambda *_: remote.task("COMPLETED") | {"contextId": "wrong"}
    check(*args, code=2)
    assert db.execute("SELECT remote_task,remote_context FROM a2a_verification WHERE operation_id=%s",
                      (op["operation_id"],)).fetchone() == tuple(remote.ids.values())
    service.respond = lambda *_: remote.task("COMPLETED", "19")
    assert "succeeded" in check(*args)
    check(op["operation_id"], "--database", dest, code=1)
    for table in ("verification", "a2a_verification", "a2a_exchange"):
        assert not db.execute(f"SELECT FROM {table} WHERE operation_id=%s", (op["operation_id"],)).fetchone()
    return evidence(service, remote, path, "get", "get", deleted_api=404, wrong_context="retained",
                    original_ref="succeeded", remaining=0)


def artifact(state, service, target, base, draft):
    remote, path, _, context = start(state, service, target, "artifact")
    assert context["artifacts"] == [{"name": "stock.txt", "version": 1, "ordinal": 1}]
    url = path + "/artifacts/1"
    response = state.user.get(url).raise_for_status()
    assert response.content == FILE and response.headers["cache-control"] == "no-store"
    assert response.headers["content-disposition"] == "attachment"
    request(state.user, path + "/artifacts/0", status=422)
    request(state.user, path + "/artifacts/2", status=404)
    request(state.owner, url, status=404)
    command(state.owner, base + "/versions/1/disable", draft=draft)
    request(state.user, url, status=409)
    return evidence(service, remote, path, sha256=sha256(response.content).hexdigest(), cross_member=404, disabled=409)


def main():
    with peer() as service, members() as state, patch.dict(
        os.environ, AET_MCP_ENDPOINTS=service.card_url + "," + service.endpoint
    ):
        lab.dual.slot(state.admin)
        ref, base, draft = connect(state.owner, service)
        target = pick(state.user, ref, "mention")
        rows = [stop(state, service, target), deleted(state, service, target),
                artifact(state, service, target, base, draft)]
        assert not state.model.book
        report = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
        assert service.token not in report
        Path(__file__).with_suffix(".jsonl").write_text(report, encoding="utf-8")
        print(report, end="")


if __name__ == "__main__":
    logging.disable(logging.INFO)
    main()
