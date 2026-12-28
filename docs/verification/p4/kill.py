"""Stop a real runner after the committed send marker but before the peer sees a request."""

import asyncio
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from time import sleep
from uuid import UUID

import psycopg
from entries import (RUN, business, emit, lab, members, publish, release, request,
                     submit, targets, warehouse)

from app.connectors import expert, security
from app.gateway import Turn
from app.scheduler import queue


def worker():
    spec = json.load(sys.stdin)
    with psycopg.connect(spec["dsn"], password=spec["password"], autocommit=True) as db:
        holder = UUID(spec["holder"])
        offer = queue.scan(db, holder)
        assert offer and offer.message.root_id == spec["root"]
        ticket = queue.claim(db, holder, offer, timedelta(seconds=8))
        assert ticket and queue.apply(db, holder, ticket, "start")
        turn = Turn(db, holder, ticket, None)
        with turn.authorized():
            pin = expert.binding(turn)
        original = security.Session.call_tool

        async def cut(self, name, args, *, authorize):
            def disconnect():
                authorize()
                os._exit(77)
            return await original(self, name, args, authorize=disconnect)

        security.Session.call_tool = cut
        asyncio.run(expert.execute(turn, pin))
        raise AssertionError("send grant was not reached")


def crash(state, peer, mode):
    user = state.user
    ref = publish(user, peer, mode=mode, name=mode)
    _, target = release(user, ref, "中断" + mode)
    preview, receipt = submit(user, target, '{"quantity":2}')
    assert "请勿重复提交" in preview["verification_notice"]
    holder = RUN.__globals__["register_slot"](state.admin)
    root = receipt["root_id"]
    assert state.db.info.user == "aet_runner"
    result = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve()), "--worker"],
        input=json.dumps(dict(dsn=state.db.info.dsn, password=state.db.pgconn.password.decode(),
                              root=root, holder=str(holder))).encode(),
        timeout=35, check=False,
    )
    assert result.returncode == 77, result.returncode
    assert not business(peer)
    task = "tasks/" + root
    before, = request(user, task)["verification"]
    assert before["observation"] == "sending" and before["queryable"] == (mode == "jobs")
    oid = before["operation_id"]
    url = task + "/operations/" + oid
    while state.admin.execute(
        "SELECT due>clock_timestamp() FROM task WHERE root_id=%s", (root,)
    ).fetchone()[0]:
        sleep(.1)
    RUN(state.db, state.admin, state.gateway, state.store, root, recovered=True, outcome="tool_unknown")
    assert request(user, url)["observation"] == "sending" and not business(peer)
    for _ in range(3):
        request(user, url + "/verify", {"revision_no": 1}, 409)
    after = request(user, url + "/stop", {})
    assert after["tracking"] == "stopped" and after["observation"] == "sending"
    assert not any(e["posted"] for e in business(peer))
    assert all(e["tool"] == "status" and e["arguments"] == {"operation_id": oid} for e in business(peer))
    assert len(business(peer)) == (3 if mode == "jobs" else 0)
    assert user.delete("conversations/" + receipt["conversation_id"]).status_code == 204
    request(user, url, status=404)
    assert state.admin.execute("SELECT observation FROM verification WHERE operation_id=%s", (oid,)).fetchone() == ("sending",)
    emit("G02-01", mode=mode, root=root, oid=oid, cut=77, epoch=2, posted=0, lookups=business(peer),
         tracking=after["tracking"], marker=after["observation"], deleted=404)


if __name__ == "__main__":
    if "--worker" in sys.argv:
        worker()
    else:
        with members() as state:
            lab.dual.slot(state.admin)
            for mode in ("submit", "jobs"):
                with warehouse(mode) as peer, targets(peer):
                    crash(state, peer, mode)
