"""Exercise PID 1 through the attached Docker channel without a scheduler or provider."""

import argparse
import json
import subprocess
import time
from contextlib import closing
from uuid import uuid4

from agentscope.state import AgentState

from app.sandbox import readiness
from app.sandbox.runtime import Runtime

DENIED = {"error": "denied"}
INFER = {
    "op": "infer",
    "name": "简答专家",
    "instructions": "Answer concisely.",
    "message": "请回答\n" + "🙂" * 31996,
}
COMPLETE = {"op": "complete", "text": "文本\n" + "\u0001" * 31997}


def check_roundtrip(runtime):
    with closing(runtime.launch(uuid4(), 1, uuid4(), "123")) as box:
        assert box.ready["agentscope"] == "2.0.13"
        assert box.ready["interfaces"] == ["lo"] and not box.ready["socket"]
        assert box.ready["pids"] < int(box.ready["limits"]["pids.max"])
        ping = {"op": "ping", "ttl": 3}
        assert box.exchange(INFER) == DENIED
        assert box.exchange(ping) == {"ok": True}
        assert box.exchange({"op": "shell", "command": "pwd"}) == DENIED
        assert box.exchange({"op": "read", "path": "a"}) == DENIED
        assert box.exchange(INFER | {"tools": ["shell"]}) == DENIED
        assert box.exchange(INFER | {"message": INFER["message"] + "!"}) == DENIED
        assert box.exchange(COMPLETE) == DENIED
        assert box.exchange(INFER) == {"kind": "model", "message": INFER["message"]}
        assert box.exchange(INFER) == DENIED
        assert box.exchange(ping) == {"ok": True}
        assert box.exchange({"op": "complete", "text": " "}) == DENIED
        result = box.exchange(COMPLETE)
        assert result["kind"] == "candidate" and result["text"] == COMPLETE["text"]
        assert box.exchange(COMPLETE) == box.exchange(INFER) == DENIED
        state = AgentState.model_validate_json(json.dumps(result["agent_state"]))
        assert state.reply_id == result["reply_id"]
        user, assistant = state.context
        assert user.role == "user" and user.content[0].text == INFER["message"]
        assert state.get_reply_message(INFER["name"]) == assistant
        assert assistant.content[0].text == COMPLETE["text"]
        assert not state.get_unfinished_tool_calls(INFER["name"])
        return box.cid


def check_expiry(runtime):
    with closing(runtime.launch(uuid4(), 2, uuid4(), "123")) as box:
        assert box.exchange({"op": "ping", "ttl": 2}) == {"ok": True}
        assert box.exchange(INFER)["kind"] == "model"
        assert box.exchange({"op": "ping", "ttl": 0.2}) == {"ok": True}
        deadline = time.monotonic() + 5
        while box.alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not box.alive()
        return box.cid


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--context", required=True)
    parser.add_argument("--arch", choices=["amd64", "arm64"], required=True)
    parser.add_argument("--agent-image", required=True)
    args = parser.parse_args()
    pool, slot = uuid4(), uuid4()
    runtime = Runtime(pool, slot, **vars(args))
    info = runtime.preflight()
    roundtrip = check_roundtrip(runtime)
    expired = check_expiry(runtime)
    base = readiness(Runtime(pool, slot, context=args.context, arch=args.arch))
    assert "agentscope" not in base["ready"]
    assert not subprocess.check_output(
        [
            "docker",
            "--context",
            args.context,
            "ps",
            "-aq",
            "--filter",
            f"label=aet.pool={pool}",
        ]
    ).strip()
    print(
        json.dumps(
            dict(
                info,
                pool=str(pool),
                roundtrip=roundtrip,
                expired=expired,
                base=base["cid"],
            )
        )
    )


if __name__ == "__main__":
    main()
