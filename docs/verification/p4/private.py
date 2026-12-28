"""Independent member and draft checks against the counting warehouse."""

import json
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "tests" / folder) for folder in ("P2-14/server", "P4-02", "e2e/external")]
from connections import publish, root, spec, targets, write
from scopes import emit, members, request
from warehouse import warehouse

sys.path.insert(0, str(ROOT / "tests/e2e/p2"))
from authority import create, run, submit


def exercise(state, peer):
    user = state.user
    before = request(user, "chat/targets")["items"]
    ref = publish(user, peer)
    assert ref["tool"] == "stock_agent" and ref["version"] == 1
    assert request(user, "chat/targets")["items"] == before
    base = f'{root()}/{ref["id"]}'
    assert state.owner.get(base + "/draft").status_code == 404
    assert state.owner.get(base + "/versions/1").status_code == 404
    assert peer.token not in user.get(base + "/draft").text
    version = request(user, base + "/versions/1")
    assert peer.token not in json.dumps(version)
    draft = request(user, base + "/draft")
    edited = write(user, base + "/draft", spec(peer) | {"timeout": 5}, draft=draft, method="PUT")
    assert not edited["verified"]
    write(user, base + "/detect", draft=draft, status=412)
    checked = write(user, base + "/detect", draft=edited)
    assert checked["verified"]
    peer.drift("output")
    write(user, base + "/publish", {"name": "结果结构变化"}, draft=checked, status=409)
    assert version == request(user, base + "/versions/1")
    assert not [r for r in peer.events() if r["method"] == "tools/call"]
    emit("X33-recheck", direct_targets_added=0, admin_draft=404, admin_version=404,
         stale_revision=412, output_drift=409, unchanged=True, business=0)
    peer.drift("none")
    current = request(user, base + "/draft")
    current = write(user, base + "/detect", draft=current)
    body = {"tool": "stock_agent", "arguments": {"date": "2026-12-01"}}
    key = uuid4().hex
    first = write(user, base + "/trial", body, draft=current, key=key)
    assert write(user, base + "/trial", body, draft=current, key=key) == first
    calls = [r for r in peer.events() if r["method"] == "tools/call"]
    assert len(calls) == 1 and calls[0]["arguments"] == body["arguments"]
    assert "stock-B-2026-12-01" in str(first)
    emit("X33-repeat", attempts=2, calls=1, args=calls[0]["arguments"], result_ref="stock-B-2026-12-01")


    create(state)
    task, _ = submit(state, state.selection)
    run(state, task, [])
    cid = state.admin.execute("SELECT conversation_id FROM root_task WHERE root_id=%s", (task,)).fetchone()[0]
    assert user.delete(f"conversations/{cid}").status_code == 204
    request(user, "tasks/" + task, status=404)
    assert request(user, base + "/versions/1") == version
    assert len([r for r in peer.events() if r["method"] == "tools/call"]) == 1
    emit("X33-delete", task_after_delete=404, immutable_connection=True, additional_business=0)


if __name__ == "__main__":
    with members() as state, warehouse() as peer, targets(peer):
        exercise(state, peer)
