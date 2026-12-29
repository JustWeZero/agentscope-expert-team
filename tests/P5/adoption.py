import json
import logging
import time
from statistics import median

from joint import RUN, business, lab, members, publish, request, rows, submit, targets, warehouse
from entries import release
from processes import emit, environment, scheduler


def exercise():
    with warehouse("jobs") as peer, members() as state, targets(peer):
        lab.dual.slot(state.admin)
        ref = publish(state.user, peer, mode="jobs")
        _, target = release(state.user, ref)
        env = environment(state)
        times, reads, handles, stops = [], [], [], []
        for index in range(5):
            _, receipt = submit(state.user, target, json.dumps({"quantity": 10 + index}))
            root = receipt["root_id"]
            RUN(state.db, state.admin, state.gateway, state.store, root, outcome="done")
            (entry,) = request(state.user, "jobs/receipts?root_id=" + root)["receipts"]
            entry.pop("saved_at")
            assert state.user.post("jobs/adopt", json=dict(entry, revision_no=2)).status_code == 404
            assert state.owner.post("jobs/adopt", json=entry).status_code == 404
            before = time.perf_counter()
            handle = request(state.user, "jobs/adopt", entry)
            times.append((time.perf_counter() - before) * 1000)
            assert request(state.user, "jobs/adopt", entry) == handle
            assert len(rows(state, root)) == 1
            handles.append(handle)
            peer.complete(handle["operation_id"])
        with scheduler(env) as worker:
            end = time.monotonic() + 40
            for handle in handles:
                path = "jobs/" + handle["job_id"]
                while request(state.user, path)["state"] != "succeeded":
                    assert time.monotonic() < end
                    worker.heartbeat()
                    time.sleep(0.2)
                before = time.perf_counter()
                page = request(state.user, path + "/result")
                reads.append((time.perf_counter() - before) * 1000)
                assert page == request(state.user, path + "/result")
                assert "quantity" in page["text"]
        for index in range(5):
            _, receipt = submit(state.user, target, json.dumps({"quantity": 20 + index}))
            root = receipt["root_id"]
            RUN(state.db, state.admin, state.gateway, state.store, root, outcome="done")
            (entry,) = request(state.user, "jobs/receipts?root_id=" + root)["receipts"]
            entry.pop("saved_at")
            handle = request(state.user, "jobs/adopt", entry)
            before = time.perf_counter()
            response = request(state.user, "jobs/" + handle["job_id"] + "/stop", {})
            stops.append((time.perf_counter() - before) * 1000)
            assert response["state"] == "stopped"
        calls = business(peer)
        assert len([e for e in calls if e["posted"]]) == 10
        assert len({e["arguments"]["operation_id"] for e in calls if e["posted"]}) == 10
        assert len([e for e in calls if e["tool"] == "read"]) == 5
        emit(
            "adoption",
            ms=times,
            cold_read=reads,
            stop=stops,
            medians=[median(t) for t in (times, reads, stops)],
            calls=calls,
        )


if __name__ == "__main__":
    logging.disable(logging.INFO)
    exercise()
