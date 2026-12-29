"""X50. Run against disposable Docker PostgreSQL, RustFS and loopback HTTP services."""

import io
import os
import shutil
import subprocess
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from cli import command

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P3-06"), str(ROOT / "tests/e2e/p2")]
from authority import MESSAGE, plan, run
from bindings import publish_model as lab_publish
from decisions import create, drive, emit, lab, members, request, submit, supervisor
from fixtures import pending
from scopes import API, once, publish, target, write

sys.path.insert(0, str(ROOT / "tests/P2-13/server"))
from performance import reported, totals

from app.scheduler import queue
from app.storage import migrate, scoped


@contextmanager
def source_release():
    with ExitStack() as stack, TemporaryDirectory() as tmp:
        for path in sorted(migrate.MIGRATIONS.glob("*.sql"))[:89]:
            shutil.copyfile(path, Path(tmp) / path.name)
        with patch.object(migrate, "MIGRATIONS", Path(tmp)):
            state = stack.enter_context(members())
        yield state


def timings(name, samples):
    emit(name, elapsed_ms=samples, median_ms=median(samples), runs=len(samples))


def baseline(db, version, cwd=ROOT):
    samples = []
    for _ in range(5):
        elapsed, output = command(module="app.storage.migrate", cwd=cwd)
        assert output == "Database is up to date."
        assert db.execute("SELECT max(version) FROM schema_migrations").fetchone() == (
            version,
        )
        samples.append(elapsed)
    timings(f"schema_noop_{version}", samples)


def seed(state):
    db, owner, member = state.admin, state.owner, state.user
    create(state)
    personal = next(
        w["workspace_id"]
        for w in request(owner, "auth/me")["workspaces"]
        if w["kind"] == "personal"
    )
    request(owner, "auth/workspace", {"workspace_id": personal})
    model = lab_publish(owner, state.model, "models", "chat", True)
    agent = write(
        owner, "agents", {"name": "受控预置", "kind": "native", "model": model}, 201
    )["id"]
    tag = owner.get(f"agents/{agent}/draft").raise_for_status().headers["etag"]
    write(owner, f"agents/{agent}/releases", {"name": "初版"}, tag=tag)
    policy = {
        "source_id": agent,
        "version": 1,
        "all_spaces": True,
        "include_future": True,
    }
    preview = request(owner, "presets/preview", policy)
    request(owner, "presets/apply", policy | {"fingerprint": preview["fingerprint"]})
    assert request(member, "presets")["items"][0]["name"] == "受控预置"
    request(owner, "auth/workspace", {"workspace_id": state.public})
    shared = write(
        owner,
        API,
        {
            "kind": "supervisor",
            "name": "空间主管",
            "model": state.model_ref,
            "team": {"mode": "summary_only"},
        },
        201,
    )["id"]
    publish(owner, shared, "空间主管初版")
    target(member, shared)
    original = write(
        owner,
        API,
        {
            "kind": "supervisor",
            "name": "原主管",
            "model": state.model_ref,
            "is_default": True,
            "team": {"mode": "summary_only"},
        },
        201,
    )["id"]
    publish(owner, original, "原主管初版")
    target(member, original)
    state.model.book.clear()
    root, _ = submit(state, state.selection)
    drive(
        state, root, "核对", "waiting", tools=[("ask_user", {"question": "哪一批？"})]
    )
    (question,) = request(member, "questions")["questions"]
    ref = {"origin": "personal", "id": state.aid, "version": 1}
    selection = supervisor(state, ref, team={"mode": "autonomous"})
    fingerprint = request(member, "chat/preview", selection)["fingerprint"]
    goal = dict(selection, message=MESSAGE, command="submit", fingerprint=fingerprint)
    goal_key = once()
    receipt = request(member, "tasks", goal, **goal_key)
    trial = {"plan_id": plan(state, "live")["plan_id"], "message": MESSAGE}
    new_trial = {"plan_id": plan(state, "live")["plan_id"], "message": MESSAGE}
    trial_key = once()
    trial_receipt = request(member, "trials", trial, 201, **trial_key)
    unresolved, _ = submit(state, state.selection)
    scope = lab.integration.actor_scope(db, request(member, "auth/me"))
    with scoped(db, scope):
        query_ref = pending(db, int(unresolved))
    before = request(member, f"tasks/{unresolved}")["verification"]
    assert before[0]["query_ref"] == query_ref

    def drain():
        os.environ["TASK_ADMISSION_OPEN"] = "0"
        start = perf_counter()
        follow = goal | {
            "conversation_id": receipt["conversation_id"],
            "message": "再核对一次",
        }
        for path, body in (("trials", new_trial), ("tasks", follow)):
            assert (
                request(member, path, body, 409, **once())["error"]["code"]
                == "admission_closed"
            )
        assert request(member, "trials", trial, 201, **trial_key) == trial_receipt
        assert request(member, "tasks", goal, **goal_key) == receipt
        emit(
            "X50-admission",
            rejections=[409, 409],
            replays=2,
            http_check_ms=round((perf_counter() - start) * 1000, 2),
        )

    def complete():
        drive(state, receipt["root_id"], "已核对")
        assert len(state.model.book) == 1
        with reported(totals(9, 6)):
            run(state, trial_receipt["root_id"], [("calculate", {"expression": "6*7"})])
        assert len(state.model.book) == 2
        assert request(member, "usage?account=trial")["total"]["calls"] == 2
        calls = db.execute(
            """
            SELECT purpose,input_tokens,output_tokens,request_id=final_request_id
            FROM model_call m JOIN expert_output o USING(scope_id,task_id)
            WHERE m.task_id=%s AND o.final_request_id IS NOT NULL ORDER BY request_no
        """,
            (int(trial_receipt["root_id"]),),
        ).fetchall()
        assert [(row[0], row[3]) for row in calls] == [
            ("initial", False),
            ("continuation", True),
        ]
        assert all(row[1:3] == (9, 6) for row in calls)
        body = {
            key: question[key]
            for key in (
                "root_id",
                "task_id",
                "attempt_no",
                "revision_no",
                "question_id",
                "wait_version",
            )
        }
        reply = dict(body, command="reply", answer="第 82 批")
        path = f"tasks/{root}/replies"
        key = once()
        assert request(member, path, reply, **key) == request(
            member, path, reply, **key
        )
        holder = lab.dual.slot(db)
        db.execute("UPDATE executor SET v=2 WHERE holder=%s", (holder,))
        assert queue.scan(state.db, holder) is None
        claim = queue.claim

        def compete(conn, compatible, offer, duration):
            assert offer.message.root_id == root
            assert claim(conn, holder, offer, timedelta(seconds=30)) is None
            return claim(conn, compatible, offer, duration)

        with patch.object(queue, "claim", compete):
            drive(state, root, "已收到", resumed=True)
        assert len(state.model.book) == 1 and "82" in str(state.model.book)
        assert db.execute("SELECT resumed_epoch FROM execution_wait").fetchall() == [
            (2,)
        ]
        assert request(member, f"tasks/{unresolved}")["verification"] == before
        emit(
            "X50-resume",
            trial_usage=calls,
            goal_posts=1,
            resumed_posts=1,
            incompatible_claims=0,
            resumed_epoch=2,
            unresolved=1,
        )

    return personal, shared, drain, complete


def exercise(state):
    db = state.admin
    personal, shared, drain, complete = seed(state)
    workspace = state.public
    apply = ("apply", "--workspace", workspace, "--supervisor", shared, "--version", 1)
    rollback = ("rollback", "--workspace", workspace)
    drain()
    old = command("inventory")[1][0]
    assert old["schema"] == 89 and old["waiting"] == old["unresolved"] == 1
    for name in (
        "agent_publication",
        "space_agent_reference",
        "preset_receiver",
        "event",
        "chat_instance",
        "task",
        "agent_trial",
        "checkpoint",
        "supervisor_plan",
    ):
        assert old["tables"][name][0] > 0, name
    assert command(*apply, expect=1)[1][0]["error"] == "schema_upgrade_required"
    assert command("inventory")[1] == [old]
    with TemporaryDirectory() as tmp:
        archive = subprocess.check_output(
            ["git", "archive", "da361aa", "app/storage", "db/migrations"], cwd=ROOT
        )
        with tarfile.open(fileobj=io.BytesIO(archive)) as files:
            files.extractall(tmp, filter="data")
        baseline(db, 89, tmp)
    elapsed, output = command(module="app.storage.migrate")
    assert "0090_workspace_upgrade.sql" in output
    emit("X50-schema", upgrade_ms=elapsed, schema=old["schema"], missing=old["missing"])
    baseline(db, 90)
    with patch.dict(os.environ, TASK_ADMISSION_OPEN="1"):
        assert command(*apply, expect=1)[1][0]["error"] == "drain_required"
    db.execute("UPDATE executor SET v=2")
    assert command(*apply, expect=1)[1][0]["error"] == "compatible_worker_required"
    lab.dual.slot(db)
    rejected = (*apply[:3], "--supervisor", state.aid, "--version", 1)
    assert (
        command(*rejected, expect=1)[1][0]["error"] == "supervisor_or_model_unavailable"
    )
    db.execute("""
        CREATE FUNCTION interrupt_space() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.agent_id IS NOT NULL THEN RAISE EXCEPTION 'injected' USING ERRCODE='P6003'; END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER interrupt BEFORE INSERT ON workspace_upgrade
            FOR EACH ROW EXECUTE FUNCTION interrupt_space()
    """)
    first = ("apply", "--workspace", personal)
    _, stopped = command(*first, "--workspace", workspace, expect=1)
    assert stopped[0]["status"] == "applied" and stopped[1]["error"] == "P6003"
    assert command(*apply, expect=1)[1][0]["error"] == "P6003"
    assert db.execute("SELECT workspace_id FROM workspace_upgrade").fetchall() == [
        (int(personal),)
    ]
    assert command("inventory")[1][0]["defaults"] == old["defaults"]
    db.execute(
        "DROP TRIGGER interrupt ON workspace_upgrade; DROP FUNCTION interrupt_space()"
    )
    assert command(*first)[1][0]["status"] == "unchanged"
    applied, repeated, rolled = [], [], []
    for _ in range(5):
        elapsed, (change,) = command(*apply)
        assert change["status"] == "applied" and change["supervisor"] == [
            int(shared),
            1,
        ]
        assert change["model"] == [
            int(state.model_ref["id"]),
            state.model_ref["version"],
        ]
        applied.append(elapsed)
        elapsed, (again,) = command(*apply)
        assert again == change | {"status": "unchanged"}
        repeated.append(elapsed)
        new = command("inventory")[1][0]
        assert new["tables"] == old["tables"] and new["defaults"] == [
            [int(workspace), int(shared), 1]
        ]
        elapsed, (result,) = command(*rollback)
        assert (
            result["status"] == "rolled_back"
            and result["change_id"] == change["change_id"]
        )
        rolled.append(elapsed)
    for name, samples in (
        ("apply", applied),
        ("repeat", repeated),
        ("rollback", rolled),
    ):
        timings(name, samples)
    _, batch = command(*rollback, "--workspace", personal)
    assert [row["status"] for row in batch] == ["unchanged", "rolled_back"]
    assert db.execute(
        "SELECT count(*),count(rolled_back_at) FROM workspace_upgrade"
    ).fetchone() == (6, 6)
    restored = command("inventory")[1][0]
    assert (
        restored["tables"] == old["tables"] and restored["defaults"] == old["defaults"]
    )
    assert (
        not restored["applied"] and restored["unresolved"] == restored["waiting"] == 1
    )
    emit(
        "X50-rollback",
        history=old["tables"],
        duplicates=0,
        lost_operations=0,
        interrupted="P6003",
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        concurrent = list(pool.map(lambda _: command(*apply)[1][0], range(2)))
    assert sorted(row["status"] for row in concurrent) == ["applied", "unchanged"]
    assert concurrent[0]["change_id"] == concurrent[1]["change_id"]
    defaults = [
        row["agent_id"]
        for row in request(state.user, "chat/targets")["items"]
        if row["is_default"]
    ]
    assert defaults == [shared], defaults
    drain()
    complete()
    db.execute(
        "DELETE FROM space_agent_default WHERE workspace_id=%s", (int(workspace),)
    )
    assert command(*rollback, expect=1)[1][0]["error"] == "default_changed"
    db.execute(
        "INSERT INTO space_agent_default VALUES(1,%s,%s,1)",
        (int(workspace), int(shared)),
    )
    completed = command("inventory")[1][0]
    assert command(*rollback)[1][0]["status"] == "rolled_back"
    assert command("inventory")[1][0]["tables"] == completed["tables"]
    emit("X50-completed-rollback", retained=True)


def main():
    if not __debug__:
        raise RuntimeError("assertions required")
    with source_release() as state:
        exercise(state)


if __name__ == "__main__":
    main()
