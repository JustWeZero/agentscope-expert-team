"""Compare live inputs and lease state before and after each service change."""

import json
import subprocess
import sys
import time
from contextlib import closing

from cluster import OUT, SITE, ledger, project, record, release, run, sql
from workload import api, call


def inventory(user, target):
    pending = json.loads((SITE / "question").read_text())
    accepted = json.loads((SITE / "accepted").read_text())
    assert call(user, "questions")["questions"] == [pending]
    assert (
        call(user, "trials/" + accepted["trial"]["id"])["snapshot"]["state"] == "done"
    )
    assert call(user, "tasks/" + accepted["original"]["root_id"])["state"] == "done"
    status = json.loads(release("status"))
    assert status["jobs"] == 1 and status["waiting"] == 1 and not status["accepting"]
    assert status["leases"] == status["expired"] == status["queued"] == 0
    active = sql("SELECT count(*) FROM task WHERE state IN ('ready','running')")
    assert active == "0" and ledger("select count(*) from jobs") == "1"
    actual = {}
    for name in ("scheduler", "worker", "worker-secondary", "api", "web"):
        image = run(
            "docker",
            "inspect",
            "--format",
            "{{.Config.Image}}",
            project() + "-" + name + "-1",
        )
        assert image.endswith(":" + target), (image, target)
        actual[name] = image
    record(
        "inventory",
        images=actual,
        pending_question=True,
        job_count=1,
        remote_transfers=1,
        active=int(active),
    )


def switch(direction):
    target = "p6.0" if direction == "roll" else "p6rc"
    watches = ["scheduler", "worker", "worker-secondary", "api"]
    grace = {
        name: int(
            run(
                "docker",
                "inspect",
                "--format",
                "{{.Config.StopTimeout}}",
                project() + "-" + name + "-1",
            )
        )
        for name in watches
    }
    path = OUT / (direction + "-events.txt")
    ids = {
        run(
            "docker", "inspect", "-f", "{{.Id}}", project() + "-" + service + "-1"
        ): service
        for service in watches
    }
    filters = [arg for cid in ids for arg in ("--filter", "container=" + cid)]
    template = '{{.TimeNano}} {{.Action}} {{.Actor.ID}} {{index .Actor.Attributes "exitCode"}}{{index .Actor.Attributes "signal"}}'
    with (
        path.open("w") as output,
        subprocess.Popen(
            [
                "docker",
                "events",
                "--filter",
                "type=container",
                "--filter",
                "event=kill",
                "--filter",
                "event=die",
                *filters,
                "--format",
                template,
            ],
            stdout=output,
        ) as events,
    ):
        try:
            time.sleep(0.5)
            result = release(
                *(["roll", target] if direction == "roll" else ["rollback"])
            )
        finally:
            events.terminate()
            events.wait(timeout=10)
    unexpected = []
    starts = {}
    stops = {}
    for raw in path.read_text().splitlines():
        stamp, action, cid, code = raw.split()
        service = ids[cid]
        if action == "kill":
            assert code == "15" and cid not in starts and service not in stops
            starts[cid] = int(stamp)
        elif cid in starts:
            stops[service] = {
                "stop_ms": round((int(stamp) - starts.pop(cid)) / 1e6, 1),
                "exit": int(code),
            }
        else:
            unexpected.append({"service": service, "exit": int(code)})
    record(
        "stops",
        direction=direction,
        grace_seconds=grace,
        actual=stops,
        unexpected=unexpected,
    )
    assert not unexpected and not starts
    assert all(item["exit"] in (0, 143) for item in stops.values())
    assert all(stops[worker]["exit"] == 0 for worker in ("worker", "worker-secondary"))
    assert "readyz=503" in result and all(v == 150 for v in grace.values())
    assert set(stops) == set(grace)
    assert all(item["stop_ms"] < grace[name] * 1000 for name, item in stops.items())
    with closing(api()) as user:
        inventory(user, target)


if __name__ == "__main__":
    switch(sys.argv[1])
