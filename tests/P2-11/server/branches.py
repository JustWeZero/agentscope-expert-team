"""Call scoped graph and stop endpoints on deterministic, pre-dispatched branches."""

import json
from pathlib import Path
from statistics import median
import sys
from time import perf_counter
from uuid import uuid4

from tree import seed

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "P2-06/server"))
from controls import BASE, SCOPE, expect, fixture, key, submit
from app.catalog.presets import publish
from app.models.broker import Broker, Connection


def main():
    with fixture() as (_, db, user, other):

        def expert(label):
            route = Connection(SCOPE, uuid4(), "fixture", label, "deterministic")
            return publish(
                db,
                SCOPE,
                Broker("deterministic", [(route, None)]),
                route,
                name=label,
                context_limit=8192,
            )

        owner, worker, unused = map(expert, ("核对", "分支", "候选"))
        first = expect(submit(user, owner))
        root = int(first["root_id"])
        path = f"{BASE}/tasks/{root}/graph"
        nodes = seed(
            db,
            root,
            (worker.resource_id, worker.version),
            (unused.resource_id, unused.version),
        )
        extra = expect(
            submit(
                user,
                owner,
                conversation=first["conversation_id"],
                instance={"mode": "new"},
            )
        )
        another = extra["root_id"]
        newest = db.execute(
            """INSERT INTO event(scope_id,task_id,attempt_no,kind)
            SELECT 1,%s,1,'expert.delta' FROM generate_series(1,121) RETURNING event_id""",
            (nodes["left"],),
        ).fetchall()[-1][0]
        expect(other.get(path), 404)

        def fetch():
            return expect(user.get(path))

        samples = []
        for _ in range(5):
            start = perf_counter()
            g = fetch()
            samples.append(round(1000 * (perf_counter() - start), 2))
            assert len(g["recent"]) == 100 and int(g["recent"][0]["event_id"]) == newest
        assert len(g["nodes"]) == 5 and len(g["edges"]) == 4
        assert {e["kind"] for e in g["edges"]} == {"delegate", "depends"}
        assert {r["name"]: r["called"] for r in g["candidates"]} == {
            "分支": True,
            "候选": False,
        }

        def states(g):
            return {int(row["task_id"]): row["state"] for row in g["nodes"]}

        assert set(states(g).values()) == {"ready"}

        def cancel(
            name, scope, expected, player=user, headers=None, version=1, status=200
        ):
            body = dict(
                task_id=str(nodes[name]),
                attempt_no=version,
                stop_epoch="0",
                revision_no=1,
                scope=scope,
            )
            response = expect(
                player.post(path + "/stop", json=body, headers=headers or key()), status
            )
            if status == 200:
                assert list(map(int, response["stopped"])) == sorted(
                    nodes[k] for k in expected
                )

        headers = key()
        cancel("left", "branch", [], other, status=404)
        cancel("left", "branch", [], version=2, status=409)
        cancel("left", "branch", ["left", "leaf"], headers=headers)
        cancel("left", "branch", ["left", "leaf"], headers=headers)
        cancel("right", "branch", [], headers=headers, status=409)
        g = fetch()
        assert (
            states(g)[nodes["right"]] == "ready" and states(g)[nodes["top"]] == "ready"
        )
        assert states(g)[nodes["leaf"]] == "cancelled"
        cancel("top", "attempt", ["top"])
        assert states(fetch())[nodes["right"]] == "ready"
        cancel("right", "all", ["right"])
        g = fetch()
        assert all(
            n["state"] == ("ready" if n["root_id"] == another else "cancelled")
            for n in g["nodes"]
        )
        assert not any(
            a["allowed_actions"]
            for n in g["nodes"]
            if n["root_id"] == str(root)
            for a in n["attempts"]
        )
        assert (
            db.execute(
                "SELECT count(*) FROM event WHERE kind='task.cancelled'"
            ).fetchone()[0]
            == 4
        )
        assert db.execute(
            "SELECT state FROM root_task WHERE root_id=%s", (root,)
        ).fetchone() == ("cancelled",)
        db.execute(
            """UPDATE resource_version SET revoked_at=clock_timestamp()
                        WHERE (scope_id,resource_id,version)=(1,%s,%s)""",
            (worker.resource_id, worker.version),
        )
        hidden = fetch()
        assert len(hidden["nodes"]) == 2 and not hidden["edges"]
        assert not any(e["task_id"] == str(nodes["left"]) for e in hidden["recent"])
        assert all(c["name"] == "候选" for c in hidden["candidates"])
        cancel("left", "branch", [], headers=headers, status=404)
        print(
            json.dumps(
                dict(
                    case="branches",
                    recent=100,
                    newest=newest,
                    attempt=1,
                    branch=2,
                    all_remaining=1,
                    stale=409,
                    other=404,
                    peer_active=True,
                    hidden_after_revoke=3,
                    graph_ms=samples,
                    median_ms=median(samples),
                    status="PASS",
                )
            )
        )


if __name__ == "__main__":
    main()
