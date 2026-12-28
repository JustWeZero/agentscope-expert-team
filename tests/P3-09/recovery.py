"""Compare a supervisor's first visible progress after a fresh lease on the same schema."""

import importlib
from pathlib import Path
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/P3-06"))
from decisions import create, drive, emit, members, step, submit, supervisor
from app.team import decision
from app.team.decision import commit

BASE = "c6cb071"


def measure(state, selected, ref, implementation):
    root, _ = submit(state, selected)
    parent = drive(state, root, dict(action="delegate", **step("清点", ref)), "waiting")
    child = drive(state, root, "可用量7件")
    sizes = {"read": [], "write": []}
    store = state.store
    get, put = store.get, store.put

    def read(*args):
        data = get(*args)
        sizes["read"].append(len(data))
        return data

    def write(key, data):
        put(key, data)
        sizes["write"].append(len(data))

    with (
        patch.object(store, "get", read),
        patch.object(store, "put", write),
        patch.object(decision, "prepare", implementation.prepare),
        patch.object(commit, "commit", implementation.commit.commit),
    ):
        drive(state, root, "可用量7件", resumed=True)
    db = state.admin
    elapsed = db.execute(
        """SELECT extract(epoch FROM e.occurred_at - i.began_at)*1000
        FROM event e JOIN team_interval i USING(scope_id,task_id)
        WHERE e.task_id=%s AND e.kind='task.done' AND i.phase='active'
        ORDER BY i.interval_id DESC LIMIT 1""",
        (int(parent.task_id),),
    ).fetchone()[0]
    assert elapsed > 0 and db.execute(
        "SELECT count(*) FROM model_call WHERE task_id=%s", (int(child.task_id),)
    ).fetchone() == (1,)
    return dict(ms=round(float(elapsed), 3), **sizes)


with TemporaryDirectory() as folder, members() as state:
    package = Path(folder) / "baseline_decision"
    package.mkdir()
    for name in ("__init__.py", "commit.py"):
        (package / name).write_bytes(
            subprocess.check_output(
                ["git", "show", f"{BASE}:app/team/decision/{name}"], cwd=ROOT
            )
        )
    sys.path.insert(0, folder)
    old = importlib.import_module(package.name)
    importlib.import_module(package.name + ".commit")
    create(state)
    ref = dict(origin="personal", id=state.aid, version=1)
    selected = supervisor(
        state, ref, team=dict(steps=[dict(key="清点", candidate=ref)])
    )
    samples = {"prior": [], "current": []}
    for i in range(6):
        for name in samples if i % 2 else reversed(samples):
            got = measure(state, selected, ref, old if name == "prior" else decision)
            if i:
                samples[name].append(got)
    times = {name: median(s["ms"] for s in items) for name, items in samples.items()}
    emit(
        "recovery",
        base=BASE,
        samples=samples,
        median_ms=times,
        ratio=round(times["current"] / times["prior"], 3),
    )
