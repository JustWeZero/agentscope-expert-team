"""PI-14. Use a live scheduler grant, isolated process and pinned local Linux guest."""

import base64
import json
import runpy
import sys
from contextlib import closing
from pathlib import Path
from time import perf_counter
from uuid import uuid4
from types import SimpleNamespace

import psycopg

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "P1-10"))
import lab_env
from isolation import bound, open_box
from lab_env import Actor, User, digest, docker, emit, live, scheduler
from app.tools import work_files, Denied
from app.checkpoints.payload import Snapshot
from app.sandbox import Handle
from app.storage import Scope
from contracts.tools.native import Edit, NoArgs, Read
from contracts.worker import Ticket

cluster = runpy.run_path(str(HERE.parent / "P1-06/cluster.py"))["cluster"]


def exercise(db, login, user):
    with Actor(login) as actor:
        receipt = user.submit("files")
        wire = bound(db, actor, receipt)
        handle, report = open_box(actor, wire)
        path = "records/核对.txt"
        content = "甲\r\n乙\r\n甲\r\n尾行".encode()
        initial = actor.call(
            "write", handle=handle, path=path, data=base64.b64encode(content).decode()
        )
        pin = dict(path=path, sha256=initial["sha256"])
        allocation = Handle.model_validate_json(json.dumps(handle))
        owner = allocation.owner
        ticket = Ticket.model_validate_json(json.dumps(wire))
        scope = Scope(
            int(owner.scope_id),
            int(owner.org_id),
            int(owner.workspace_id),
            int(owner.principal_id),
        )
        turn = SimpleNamespace(
            msg=ticket.offer.message,
            holder=ticket.holder,
            epoch=int(ticket.offer.lease_epoch),
        )
        snapshot = Snapshot(
            owner, 1, {path: content}, None, {path: (len(content), pin["sha256"])}
        )

        def dispatch(name, args, token=handle):
            return work_files.dispatch(
                turn, scope, snapshot, actor, token, "file_" + name, args
            )

        assert dispatch("list", NoArgs())["files"] == [dict(pin, bytes=len(content))]
        assert dispatch("read", Read(**pin, lines=1))["text"] == "甲\r\n"
        try:
            dispatch("list", NoArgs(), dict(handle, holder=str(uuid4())))
        except Denied:
            pass
        else:
            raise AssertionError("foreign handle was accepted")

        def files(operation, **fields):
            return actor.call("files", handle=handle, operation=operation, **fields)

        def elapsed(operation, **fields):
            before = perf_counter()
            result = files(operation, **fields)
            return result, round(1000 * (perf_counter() - before), 2)

        assert files("list")["files"] == [dict(pin, bytes=len(content))]
        assert files("search", **pin, query="甲")["matches"] == [1, 3]
        first = files("read", **pin, start=1, lines=2)
        assert (
            first["text"] == "甲\r\n乙\r\n"
            and first["has_more"]
            and first["total"] == 4
        )
        assert files("edit", **pin, line=1, before="甲", after="误改") == {
            "status": "conflict"
        }
        updated = dispatch("edit", Edit(**pin, line=2, before="乙", after="已核对"))
        expected = content.replace("乙".encode(), "已核对".encode())
        assert updated == {"sha256": digest(expected), "bytes": len(expected)}
        assert turn.files == {path: expected} and snapshot.files == {path: content}
        assert files("edit", **pin, line=2, before="已核对", after="过期") == {
            "status": "conflict"
        }
        assert files("read", **pin, start=1, lines=1) == {"status": "conflict"}
        pin["sha256"] = updated["sha256"]
        assert files("read", **pin, start=3, lines=2)["text"] == "甲\r\n尾行"
        assert files("command", **pin, command="sha256", timeout_ms=1000)[
            "stdout"
        ] == digest(expected)
        assert (
            files("command", **pin, command="count_lines", timeout_ms=1000)[
                "stdout"
            ].strip()
            == "3"
        )
        actor.deny(
            "files",
            handle=handle,
            operation="edit",
            **pin,
            line=4,
            before="尾行",
            after="变更\n追加",
        )
        assert files("read", **pin, start=4, lines=1)["text"] == "尾行"
        emit(
            "edits",
            first=first,
            listing=1,
            matches=[1, 3],
            stale=2,
            ambiguous=1,
            lines=4,
        )

        foreign = {**handle, "allocation": str(uuid4())}
        actor.deny("files", handle=foreign, operation="list")
        docker("exec", report["cid"], "ln", "-s", "records", "alias")
        docker("exec", report["cid"], "ln", "-s", path, "alias.txt")
        for invalid in (
            "../x",
            "/tmp/x",
            "records/../../x",
            "alias/核对.txt",
            "alias.txt",
            "C:\\x",
        ):
            actor.deny(
                "files",
                operation="read",
                handle=handle,
                path=invalid,
                sha256=pin["sha256"],
                start=1,
                lines=1,
            )
        assert len(files("list")["files"]) == 1
        actor.deny(
            "files",
            operation="command",
            handle=handle,
            **pin,
            command="other",
            timeout_ms=100,
        )
        emit(
            "authorization",
            bad_paths=6,
            symlinks=2,
            invalid_command=1,
            foreign_handle=1,
        )

        payload = b"".join(f"{n:05}\n".encode() for n in reversed(range(40000)))
        large = {"path": "series.txt", "sha256": digest(payload)}
        actor.call(
            "write",
            handle=handle,
            path=large["path"],
            data=base64.b64encode(payload).decode(),
        )
        expired, delay = elapsed("command", **large, command="sort", timeout_ms=1)
        assert expired == {"status": "timeout", "stdout": "", "truncated": False}
        sorted_data, cost = elapsed("command", **large, command="sort", timeout_ms=2000)
        assert sorted_data["truncated"] and sorted_data["stdout"].startswith(
            "00000\n00001\n"
        )
        reference = sorted_data["output"]
        segment, read_ms = elapsed(
            "read",
            path=reference["path"],
            sha256=reference["sha256"],
            start=39999,
            lines=2,
        )
        assert segment["text"] == "39998\n39999\n" and not segment["has_more"]
        emit(
            "command",
            timeout=expired["status"],
            timeout_ms=delay,
            sort_ms=cost,
            read_ms=read_ms,
            total=reference["bytes"],
            preview=len(sorted_data["stdout"]),
            tail=segment["text"],
        )
        user.cancel(receipt)
        actor.deny("files", handle=handle, operation="list")
        emit("revoked", after_cancel="denied")


def verify(name):
    lab_env.OUT = HERE / ".runtime" / name
    lab_env.OUT.mkdir(parents=True)
    fixture = live.fixture
    with cluster() as dsn, psycopg.connect(dsn, autocommit=True) as db:
        emit("environment", applied=fixture.migrate.migrate(db), pool=lab_env.POOL)
        accounts = fixture.seed(db, emit)
        auth = fixture.role(db, dsn, "aet_identity", "identity_grants.sql", emit)
        tasks = fixture.role(db, dsn, "aet_tasks", "task_grants.sql", emit)
        service = live.dispatch["scheduler_role"](db, dsn, tasks, emit)
        db.execute("INSERT INTO queue_policy VALUES(1,1,true,16,3,'sandbox')")
        with (
            live.control(auth, tasks, emit) as base,
            scheduler(service, 120, 25) as login,
        ):
            user = User(base, accounts, "owner")
            with closing(user.client):
                exercise(db, login, user)
        assert not lab_env.boxes()
    emit("PASS", active_boxes=0)


if __name__ == "__main__":
    verify(sys.argv[1])
