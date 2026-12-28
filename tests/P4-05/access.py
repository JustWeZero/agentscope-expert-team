"""Reject a changed card before dispatch, rotate, then revoke the member."""
import json
import logging
import os
import secrets
from unittest.mock import patch

from lifecycle import REV, command, connect, execute, lab, members, peer, pick, request, start, submit
from live_supervisor import DAY, emit, write


def main():
    with peer() as service, members() as state, patch.dict(
        os.environ, AET_MCP_ENDPOINTS=service.card_url + "," + service.endpoint
    ):
        lab.dual.slot(state.admin)
        admin, member = state.owner, state.user
        ref, base, draft = connect(admin, service)
        target = pick(member, ref, "mention")
        message = json.dumps({"date": DAY})
        plan, receipt = submit(member, target, message)
        service.card["version"] = "2"
        execute(state, receipt, "tool_denied")
        assert all(route == "/card" for _,route,_,_ in service.calls)
        service.card["version"] = "1"
        _, path, op, _ = start(state, service, target, "rotation")
        old_secret = service.token
        service.token = secrets.token_hex(16)
        body = dict(name="乙仓远程", protocol="a2a", binding="HTTP+JSON", stream=True,
                    allow_cancel=True, card_url=service.card_url, endpoint=service.endpoint,
                    token=service.token, capabilities=[dict(tool="stock", fields=["date"])])
        saved = command(admin, base+"/draft", body, draft=draft, method="PUT")
        tested = command(admin, base+"/detect", draft=saved)
        updated = command(admin, base+"/publish", {"name":"新版乙仓"}, draft=tested)
        assert updated["versions"][1]["disabled"]
        assert service.token not in str(updated) and old_secret not in str(updated)
        request(member, "chat/preview", target, status=409)
        write(member, "tasks", dict(**target, command="submit", message=message, fingerprint=plan["fingerprint"]),409)
        request(member, path+"/verify", REV, status=409)
        assert service.calls[-1][1].endswith("/tasks/task-rotation") and not service.calls[-1][-1]
        assert request(member, path)["observation"] == "accepted"
        assert len([route for _,route,_,_ in service.calls if "message:" in route]) == 1
        fresh, = [t for t in request(member, "chat/targets")["items"] if t["kind"]=="external"]
        current = dict(mode="mention", resource_id=fresh["resource_id"], version=fresh["version"])
        preview = request(member, "chat/preview", current)
        assert preview["capability"]["version"] == 2
        before = len(service.calls)
        person = request(member, "auth/me")["principal_id"]
        assert admin.delete(f"spaces/{state.public}/members/{person}").status_code == 204
        request(member, "chat/preview", current, status=409)
        write(member,"tasks",dict(**current, command="submit", message=message,
                                  fingerprint=preview["fingerprint"]),409)
        assert len(service.calls) == before
        emit("A2A-access", drift="tool_denied", changed_card_submissions=0, new_version=2, old_disabled=True,
             old_preview=409, verify_original=409, operation=op["operation_id"], rebound=False,
             revoked_preview=409, revoked_submit=409, revoked_requests=0)


if __name__ == "__main__":
    logging.disable(logging.INFO)
    main()
