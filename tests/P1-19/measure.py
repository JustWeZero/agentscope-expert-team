"""X05. Time the authenticated policy change and its denials on a fresh database."""

import json
import secrets
import sys
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "P1-16"))
import lab

lab.OUT = HERE / ".runtime"


def setup(key, owner, member):
    password = "Aa1" + secrets.token_hex(16)
    data = {"email": "owner@example.test", "password": password, "setup_key": key}
    assert owner.post("auth/setup", json=data).status_code == 201
    person = {"email": "member@example.test", "password": password}
    assert member.post("auth/register", json=person).status_code == 201
    return person


def run(name, candidate):
    with (
        lab.environment(name) as (url, db, key, emit),
        lab.client(url) as owner,
        lab.client(url) as member,
    ):
        setup(key, owner, member)
        for i in range(7):
            mode = "closed" if i % 2 == 0 else "open"
            for client, status in ((member, 403), (owner, 200)):
                result = client.patch("auth/registration", json={"mode": mode})
                assert result.status_code == status
                if status == 200:
                    assert result.json() == {"mode": mode}
                else:
                    assert result.json()["error"]["code"] == "registration_forbidden"
                emit(
                    "sample",
                    metric=f"registration_{status}",
                    request_id=result.headers["x-request-id"],
                )
            if candidate:
                result = member.get("settings")
                assert result.status_code == 200 and not result.json()["manage_presets"]
                emit(
                    "sample",
                    metric="settings",
                    request_id=result.headers["x-request-id"],
                )
        assert db.execute("SELECT registration_mode FROM organization").fetchone() == (
            "closed",
        )
    rows = [
        json.loads(line)
        for line in (lab.OUT / f"{name}.jsonl").read_text(encoding="utf8").splitlines()
    ]
    times = {r["request_id"]: r["ms"] for r in rows if r["case"] == "http"}
    for metric in sorted({r["metric"] for r in rows if r["case"] == "sample"}):
        samples = [
            round(times[r["request_id"]], 3) for r in rows if r.get("metric") == metric
        ]
        assert len(samples) == 7
        print(
            json.dumps(
                dict(
                    metric=metric,
                    ms=samples,
                    median=median(samples),
                    head=rows[0]["head"],
                )
            )
        )


if __name__ == "__main__":
    run(sys.argv[1], "--candidate" in sys.argv)
