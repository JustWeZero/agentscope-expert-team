"""Inject a rate-limited status query, then recover without re-submitting the job."""

from cluster import ledger, project, record, run, sql, wait_for
from drain import callback


def fault(mode):
    assert mode in ("limited", "ok")
    run(
        "docker",
        "exec",
        project() + "-provider",
        "python",
        "-c",
        "import sqlite3;db=sqlite3.connect('/tmp/warehouse.db',isolation_level=None);"
        f"db.execute(\"update config set fault='{mode}'\")",
    )


def exercise():
    prior = int(sql("SELECT callback_seq FROM external_job"))
    fault("limited")
    try:
        callback(prior + 1)
        wait_for(lambda: sql("SELECT error FROM external_job") == "query_rate_limited")
        assert sql("SELECT state FROM external_job") == "running"
        record(
            "limited",
            error="query_rate_limited",
            state="running",
            failures=int(sql("SELECT failures FROM external_job")),
        )
    finally:
        fault("ok")
    wait_for(
        lambda: sql("SELECT failures=0 AND error IS NULL FROM external_job") == "t"
    )
    assert ledger("SELECT count(*) FROM jobs") == "1"
    record("query_recovered", failures=0, submitted=1)


def terminal(user):
    """One additional operation, deliberately failed by the remote application."""
    import json
    from types import SimpleNamespace

    from cluster import PEER, SITE, TLS, release
    from workload import call, command, definition, publish

    ref = publish(
        user,
        SimpleNamespace(url=TLS, token=(PEER / "rotated").read_text()),
        mode="jobs",
        name="异常核对",
    )
    model = json.loads((SITE / "definitions").read_text())["model"]
    expert = definition(
        user,
        model,
        "异常调拨",
        job_connection=ref,
        tools=[{"name": t} for t in ("start_job", "read_job", "ask_user")],
    )
    root = call(user, "tasks", command(user, expert, "再次调拨，等待确认。"))["root_id"]
    wait_for(lambda: call(user, "questions")["questions"])
    run(
        "docker",
        "exec",
        project() + "-provider",
        "python",
        "-c",
        "import sqlite3;db=sqlite3.connect('/tmp/warehouse.db',isolation_level=None);"
        "assert db.execute(\"update jobs set state='failed' where state='accepted'\").rowcount==1",
    )
    wait_for(
        lambda: sql("SELECT count(*) FROM external_job WHERE state='failed'") == "1"
    )
    assert json.loads(release("status"))["exceptions"] == 1
    task = "tasks/" + root
    cancel = next(
        a for a in call(user, task)["allowed_actions"] if a["command"] == "cancel"
    )
    call(user, task + "/cancel", cancel)
    assert call(user, task)["state"] == "cancelled"
    assert ledger("SELECT count(*) FROM jobs") == "2"
    assert (
        sql("SELECT count(*) FROM root_task WHERE state IN ('active','waiting')") == "0"
    )
    assert not call(user, "questions")["questions"]
    status = json.loads(release("status"))
    assert (
        status["leases"] == status["queued"] == status["expired"] == status["jobs"] == 0
    )
    record(
        "terminal",
        deliberate_transfers=2,
        provider_journal=2,
        failed=1,
        open_questions=0,
        active_roots=0,
        reported_waiting=status["waiting"],
    )
    assert status["waiting"] == 0 and status["exceptions"] == 1
    assert "readyz=200" in release("smoke")


if __name__ == "__main__":
    exercise()
