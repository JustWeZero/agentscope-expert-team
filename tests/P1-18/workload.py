"""Compare the same real HTTP workload on the baseline and candidate."""

import json
import hashlib
import os
import secrets
import sys
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "P1-16"))
import lab
from app import api, identity

OUT = HERE / ".runtime"
MESSAGE = "X04 controlled download"
ME = "auth/me"
SNAP = "tasks/1"
STREAM = SNAP + "/stream"
SCOPED = "organizations/1/workspaces/1/" + SNAP
FILE = SCOPED + "/snapshot.json"
KEYS = "auth/keys"


def credentials(name):
    return {"email": name + "@example.test", "password": "A7" + secrets.token_hex(12)}


def issue(name="build", seconds=600):
    expires = datetime.now(UTC) + timedelta(seconds=seconds)
    return {"name": name, "expires_at": expires.isoformat()}


def seed(db, owner):
    db.execute("""
        INSERT INTO resource(scope_id,kind,name) VALUES (1,'agent','fixture');
        INSERT INTO resource_version
        SELECT scope_id,resource_id,1,sha256('fixture'),gen_random_uuid(),NULL FROM resource;
        INSERT INTO queue_policy VALUES (1,1,true,100,1,'probe');
        INSERT INTO executor VALUES
            (gen_random_uuid(),sha256('X04 fixture'),1,'direct','probe',
             clock_timestamp() + interval '1 hour');
    """)
    result = owner.post(
        "tasks", headers={"Idempotency-Key": "submit18"},
        json=dict(command="submit", resource_id="1", version=1, message=MESSAGE),
    )
    assert result.status_code == 200 and result.json()["root_id"] == "1"


@contextmanager
def environment(name):
    with (
        patch.object(lab, "OUT", OUT),
        patch.dict(os.environ, TASK_ADMISSION_OPEN="1"),
        lab.environment(name) as (url, db, key, emit),
        lab.client(url) as owner,
    ):
        account = credentials("owner")
        setup = owner.post("auth/setup", json=account | {"setup_key": key})
        assert setup.status_code == 201 and setup.json()["workspace_id"] == "1"
        seed(db, owner)
        emit("workload", accounts=1, concurrency=1, task=1, message=MESSAGE,
             scripts={p.name: hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
                      for p in HERE.glob("*.py")})
        yield url, db, owner, account, emit


def summary(name, rounds):
    rows = [json.loads(line) for line in (OUT / f"{name}.jsonl").read_text(encoding="utf8").splitlines()]
    assert rows[-1]["case"] == "PASS"
    http = {row["request_id"]: row for row in rows if row["case"] == "http"}
    data = defaultdict(list)
    revoked = []
    for row in rows:
        if row["case"] != "sample":
            continue
        trace = http[row["request_id"]]
        assert trace["status"] == row["status"]
        if row["metric"].startswith("revoked."):
            assert row["costs_ms"]["authenticate"] > 0
            revoked.append(trace["status"])
        data[row["metric"]].append(trace["ms"])
    for metric, values in data.items():
        assert len(values) == rounds
        print(metric, *(round(f(values), 2) for f in (median, min, max)))
    if revoked:
        assert len(revoked) == rounds * 4 and set(revoked) == {401}
        print("post-revocation checks", len(revoked), "accepted", sum(s < 400 for s in revoked))


def measure(name, candidate, paired):
    rounds = 15 if paired else 5
    with (
        environment(name) as (url, db, owner, account, emit),
        lab.client(url) as expired,
        lab.client(url) as bearer,
        ExitStack() as stack,
    ):
        costs = defaultdict(float)

        def watch(module, attr):
            original = getattr(module, attr)

            def timed(*args, **kwargs):
                start = perf_counter()
                try:
                    return original(*args, **kwargs)
                finally:
                    costs[attr] += 1000 * (perf_counter() - start)

            stack.enter_context(patch.object(module, attr, timed))

        watch(api, "connect")
        watch(identity, "authenticate")
        watch(identity, "derive")
        if candidate:
            watch(api.tokens, "authenticate")

        def call(client, metric, path, status=200, method="GET", **kwargs):
            if paired:
                assert sys.stdin.readline().strip() == "next"
            costs.clear()
            start = perf_counter()
            result = client.request(method, path, **kwargs)
            ms = 1000 * (perf_counter() - start)
            assert result.status_code == status, (metric, result.status_code)
            assert result.headers["cache-control"] == "no-store"
            emit("sample", metric=metric, round=n, request_id=result.headers["x-request-id"],
                 status=status, bytes=len(result.content), client_ms=ms, costs_ms=dict(costs))
            if status == 401:
                assert result.json()["error"]["code"] == "unauthenticated"
                return
            if status == 204:
                assert not result.content
                return
            if path == STREAM:
                assert '"kind":"task.cancelled"' in result.text and 'task.submitted' not in result.text
                return
            return result.json()

        action = owner.get(SNAP).json()["allowed_actions"][0]
        stopped = owner.post(SNAP + "/cancel", json=action, headers={"Idempotency-Key": "stop18"})
        assert stopped.status_code == 200
        expired.cookies.update(owner.cookies)
        assert owner.post("auth/logout", json={}).status_code == 204
        if paired:
            emit("ready")
        for n in range(1, rounds + 1):
            assert call(owner, "login", "auth/login", method="POST", json=account)["is_owner"]
            assert call(owner, "select", "auth/workspace", method="POST",
                        json={"workspace_id": "1"})["workspace_id"] == "1"

            def read(client, kind):
                assert call(client, kind + ".me", ME)["email"] == account["email"]
                assert call(client, kind + ".list", "conversations")["recent"][0]["title"] == MESSAGE
                assert call(client, kind + ".task", SNAP)["message"] == MESSAGE
                assert call(client, kind + ".events", SNAP + "/events")["cursor"] == "2"
                call(client, kind + ".stream", STREAM, headers={"Last-Event-ID": "1"})

            read(owner, "session")
            for path in (ME, SNAP, STREAM):
                call(expired, "logged_out." + path, path, 401)
            if candidate and not paired:
                record = call(owner, "issue", KEYS, 201, "POST", json=issue())
                bearer.headers["Authorization"] = "Bearer " + record["token"]
                assert call(owner, "keys", KEYS)["keys"][0]["key_id"] == record["key_id"]
                read(bearer, "key")
                assert call(bearer, "download", FILE)["message"] == MESSAGE
                call(owner, "revoke", KEYS + "/" + record["key_id"], 204, "DELETE")
                for path in (ME, SNAP, STREAM, FILE):
                    call(bearer, "revoked." + path, path, 401)
            call(owner, "logout", "auth/logout", 204, "POST", json={})
            emit("round_done", round=n)
    summary(name, rounds)


if __name__ == "__main__":
    measure(sys.argv[1], "--candidate" in sys.argv, "--paired" in sys.argv)
