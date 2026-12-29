"""Three clients, a real nginx prefix, and isolated P3 member, model and execution fixtures."""

import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests/P3-07")]
from scenario07 import ask, drive, emit, lab, members, release, request, step, write


@contextmanager
def proxy(url):
    config = (ROOT / "examples/nginx.conf").read_text("utf-8")
    config = config.replace(
        "api:8000", "host.docker.internal:" + str(httpx.URL(url).port)
    )
    nginx = f"events {{}} http {{ server {{ listen 8080; {config} }} }}"
    cid = subprocess.check_output(
        [
            "docker",
            "run",
            "--pull=never",
            "-d",
            "-p",
            "127.0.0.1::8080",
            "nginx:latest",
            "sh",
            "-ec",
            'printf "%s" "$1" > /etc/nginx/nginx.conf; exec nginx -g "daemon off;"',
            "nginx",
            nginx,
        ],
        text=True,
    ).strip()
    try:
        address = subprocess.check_output(
            ["docker", "port", cid, "8080/tcp"], text=True
        ).strip()
        base = "http://" + address + "/aet"
        with httpx.Client(trust_env=False) as client:
            for _ in range(30):
                try:
                    if (
                        client.get(base + "/api/v1/system/info", timeout=2).status_code
                        == 200
                    ):
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.2)
            else:
                raise AssertionError("nginx could not reach the loopback API")
            assert client.get(base + "/api/v1/tasks/1").status_code == 401
        yield base
    finally:
        subprocess.run(["docker", "logs", cid], check=True)
        subprocess.run(
            ["docker", "rm", "-f", cid], check=True, stdout=subprocess.DEVNULL
        )


def team(state):
    lab.dual.slot(state.admin)
    refs = []
    steps = []
    for label, tool in (("甲", "ask_user"), ("乙", "calculate")):
        aid, _ = release(state, label + "专员", kind="native", tools=[{"name": tool}])
        ref = {"origin": "personal", "id": aid, "version": 1}
        refs.append(ref)
        steps.append(
            {
                "key": label,
                "candidate": ref,
                "output_fields": ["数量"],
                "allowed_tools": [tool] if label == "甲" else [],
                "depends_on": [] if label == "甲" else ["甲"],
            }
        )
    _, rid = release(
        state, "双仓主管", kind="supervisor", candidates=refs, team={"steps": steps}
    )
    return rid, refs


def workflow(state, run, rid, refs):
    key = uuid4().hex
    receipt = run("submit", rid, "1", key, "清点甲乙两仓")
    assert set(receipt) == {"command", "receipt_id", "conversation_id", "root_id"}
    assert receipt == run("submit", rid, "1", key, "清点甲乙两仓")
    root = receipt["root_id"]
    path = "tasks/" + root
    first = run("next", root, "0")
    drive(state, root, dict(action="delegate", **step("甲", refs[0])), "waiting")
    ask(state, root, "甲仓多少箱？")
    cursor = first["event_id"]
    next_event = run("next", root, cursor)
    assert next_event["previous"] == cursor and int(next_event["event_id"]) > int(
        cursor
    )
    assert (
        next_event["event_id"]
        == request(state.user, path + "/events?after=" + cursor)["events"][0][
            "event_id"
        ]
    )
    (question,) = run("read", root)["snapshot"]["questions"]
    invalid = {
        k: question[k]
        for k in (
            "root_id",
            "revision_no",
            "task_id",
            "attempt_no",
            "question_id",
            "wait_version",
        )
    }
    invalid.update(
        wait_version=invalid["wait_version"] + 1, command="reply", answer="错答"
    )
    write(state.user, path + "/replies", invalid, 409)
    answered = run("reply", root, question["question_id"], uuid4().hex, "甲仓七箱")
    assert answered["root_id"] == root and not request(state.user, path)["questions"]
    drive(state, root, {"数量": 7}, resumed=True)
    assert "甲仓七箱" in str(state.model.book)
    drive(
        state, root, dict(action="delegate", **step("乙", refs[1])), "waiting", epoch=2
    )
    drive(
        state, root, "无效", "tool_denied", tools=[("calculate", {"expression": "1+2"})]
    )
    drive(state, root, {"action": "partial"}, epoch=3)
    read = run("read", root)
    view = read["snapshot"]
    assert view["partial"] and not view["failed"] and view["unmet_requirements"]
    assert read["result"] and view["final_result_ref"]
    assert [child["state"] for child in read["children"]] == ["done", "failed"]
    assert (
        len(view["sources"]) == 1
        and view["sources"][0]["task_id"] == question["task_id"]
    )
    request(state.owner, path, status=404)
    emit(
        "X49-client",
        client=run.name,
        root=root,
        state=view["state"],
        children=2,
        submit_receipts=1,
        cursor=[cursor, next_event["event_id"]],
        stale_reply=409,
        other_account=404,
        source=view["sources"][0]["ref"],
        content_chars=len(read["result"]),
    )


def main():
    with members() as state, proxy(state.url) as base:
        expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        token = request(
            state.user, "auth/keys", {"name": "X49", "expires_at": expires}, 201
        )["token"]
        rid, refs = team(state)
        bash = os.getenv("BASH") or shutil.which("bash")
        for binary, file in (
            (sys.executable, "workflow.py"),
            ("node", "workflow.mjs"),
            (bash, "workflow.sh"),
        ):

            def run(*args, binary=binary, file=file):
                result = subprocess.check_output(
                    [binary, "examples/" + file, *args],
                    cwd=ROOT,
                    timeout=35,
                    env={
                        **os.environ,
                        "AET_BASE": base,
                        "AET_TOKEN": token,
                        "PYTHON": sys.executable,
                    },
                )
                return json.loads(result)

            run.name = file
            workflow(state, run, rid, refs)


if __name__ == "__main__":
    main()
