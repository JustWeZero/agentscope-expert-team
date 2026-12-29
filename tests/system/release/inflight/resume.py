"""Complete the same job and answer the same question while admission is closed."""

import json
import secrets
from contextlib import closing
from hashlib import sha256

from cluster import (
    PEER,
    SITE,
    compose,
    ledger,
    project,
    record,
    release,
    run,
    sql,
    wait_for,
)
from drain import callback
from workload import api, call


def rotate(user, job):
    path = "jobs/" + job + "/reauthorize"
    new_token = secrets.token_hex(24)
    (PEER / "rotated").write_text(new_token)
    digest = sha256(("Bearer " + new_token).encode()).hexdigest()
    run(
        "docker",
        "exec",
        "-i",
        project() + "-provider",
        "python",
        "-c",
        "import sqlite3,sys; db=sqlite3.connect('/tmp/warehouse.db',isolation_level=None);"
        "db.execute('update config set digest=?,version=version+1',(bytes.fromhex(sys.stdin.read().strip()),))",
        stdin=digest,
    )
    rejected = call(user, path, {"token": (PEER / "mcp_token").read_text()}, 409)
    assert rejected["error"]["code"] == "job_reauthorization_required"
    call(user, path, {"token": new_token}, 204)
    assert new_token not in compose("logs", "--no-color")
    record(
        "rotate",
        old_status=409,
        new_status=204,
        grants=int(sql("SELECT count(*) FROM job_read_grant WHERE revoked_at IS NULL")),
    )


def finish(user):
    assert sql("SELECT accepting FROM deployment_admission") == "f"
    q = json.loads((SITE / "question").read_text())
    job = sql("SELECT job_id FROM external_job")
    assert call(user, "questions")["questions"] == [q]
    rotate(user, job)
    # Change only the private provider's independent state.
    run(
        "docker",
        "exec",
        project() + "-provider",
        "python",
        "-c",
        "import sqlite3;db=sqlite3.connect('/tmp/warehouse.db',isolation_level=None);"
        "assert db.execute(\"update jobs set state='succeeded' where state='accepted'\").rowcount==1",
    )
    callback(int(sql("SELECT callback_seq FROM external_job")) + 1)
    wait_for(lambda: sql("SELECT state FROM external_job") == "succeeded")
    assert "7" in call(user, "jobs/" + job + "/result")["text"]
    answer = {
        k: q[k]
        for k in (
            "root_id",
            "revision_no",
            "task_id",
            "attempt_no",
            "question_id",
            "wait_version",
        )
    }
    path = "tasks/" + q["root_id"]
    answer.update(command="reply", answer="北区")
    key = secrets.token_hex(20)
    receipt = call(user, path + "/replies", answer, key=key)
    assert call(user, path + "/replies", answer, key=key) == receipt
    wait_for(lambda: call(user, path)["state"] in ("done", "failed"))
    final = call(user, path)
    assert final["state"] == "done" and "7" in final["answer"]
    assert not call(user, "questions")["questions"]
    assert ledger("SELECT count(*) FROM jobs") == "1"
    assert (
        sql("SELECT count(*) FROM task WHERE state IN ('ready','running','waiting')")
        == "0"
    )
    assert (
        sql("SELECT count(*) FROM root_task WHERE state IN ('active','waiting')") == "0"
    )
    assert sql("SELECT count(*) FROM execution_wait WHERE resumed_epoch IS NULL") == "0"
    for pool in sql("SELECT pool_id FROM deployment_slots").splitlines():
        assert not run("docker", "ps", "-q", "--filter", "label=aet.pool=" + pool)
    record(
        "restored",
        original_question=True,
        reply=200,
        replay=200,
        job_result=200,
        job_submissions=1,
        orphaned=0,
        sandbox_running=0,
    )
    release("resume")
    assert "readyz=200" in release("smoke")


if __name__ == "__main__":
    with closing(api()) as user:
        finish(user)
