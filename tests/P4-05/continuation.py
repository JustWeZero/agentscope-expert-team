"""Personal JSON-RPC publication and explicit post-completion context reuse."""
import json
import os
from unittest.mock import patch

from live_supervisor import connect, emit, members, peer, pick, request, schedule, submit
from entries import lab


def main():
    messages = []

    def respond(path, rpc):
        assert rpc["method"] == "SendMessage"
        msg = rpc["params"]["message"]
        messages.append((msg["messageId"], msg.get("taskId"), msg.get("contextId")))
        assert json.loads(msg["parts"][0]["text"]) == {"date": "2026-12-01"}
        answer = {"role": "ROLE_AGENT", "messageId": "reply-" + str(len(messages)),
                  "contextId": "ctx-" + str(1 if len(messages) < 3 else 2), "parts": [{"text":"十九件"}]}
        return {"jsonrpc":"2.0","id":rpc["id"],"result":{"message":answer}}

    with peer() as service, members() as state, patch.dict(os.environ,
            AET_MCP_ENDPOINTS=",".join([service.card_url, service.endpoint])):
        lab.dual.slot(state.admin)
        user = state.user
        service.respond = respond
        ref, _, _ = connect(user, service, shared=False, binding="JSONRPC", stream=False, continue_context=True)
        target = pick(user, ref, mode="mention")
        roots = []
        for i in range(3):
            args = {"conversation_id": conversation} if i == 1 else {}
            plan, receipt = submit(user, target, '{"date":"2026-12-01"}', **args)
            assert plan["capability"]["continue_context"]
            root = receipt["root_id"]
            roots.append(root)
            schedule(state, root, "done", external=True)
            result = request(user, "tasks/"+root)
            assert "十九件" in result["answer"]
            conversation = result["conversation_id"]
        assert [m[1:] for m in messages] == [(None,None),(None,"ctx-1"),(None,None)]
        assert len(set(m[0] for m in messages)) == 3
        assert all(valid for _, path, _, valid in service.calls if path != "/card")
        emit("A2A-continuation", binding="JSONRPC", roots=roots, messages=messages, authorized=True)


if __name__ == "__main__":
    main()
