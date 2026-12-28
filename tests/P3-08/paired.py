"""Compare one admitted delegation against the integrated P3-06 batch path."""

import importlib
import subprocess
import sys
from datetime import timedelta
from itertools import permutations
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from flow import ROOT, create, drive, emit, members, step, submit

from app.scheduler import queue
from app.team import batch
from app.team.decision import resolve

BASE = "2f7398f"


def exercise(state, baseline):
    from decisions import lab, supervisor

    create(state)
    ref = {"origin": "personal", "id": state.aid, "version": 1}
    root, _ = submit(state, supervisor(state, ref))
    parent = drive(state, root, {"action": "delegate", **step("来源", ref)}, "waiting")
    source = drive(state, root, {"id": "00071"})
    db = state.db
    holder = lab.dual.slot(state.admin)
    offer = queue.scan(db, holder)
    assert offer.message.task_id == parent.task_id
    ticket = queue.claim(db, holder, offer, timedelta(seconds=120))
    assert ticket and queue.apply(db, holder, ticket, "start")
    sid = int(parent.scope_id)
    pin = {
        "task_id": source.task_id,
        "attempt_no": 1,
        "pointer": "/id",
        "type": "string",
    }
    args = step(
        "复核", ref, action_id="bench", revision_no=1, attempt_no=1, stop_epoch="0"
    )
    literal = args | {
        "inputs": {"id": "00071"},
        "start_after": [{"task_id": source.task_id, "attempt_no": 1}],
    }
    variants = {
        "base": (baseline, baseline.Batch(**literal)),
        "direct": (batch, batch.Batch(**literal)),
        "selected": (
            batch,
            batch.Batch(**args, inputs={"id": pin}, reason="按回执查验"),
        ),
    }
    samples = {name: [] for name in variants}
    with queue.execution(db, holder, ticket):
        for index, order in enumerate([tuple(variants), *permutations(variants)]):
            for name in order:
                path, proposal = variants[name]
                with db.transaction(force_rollback=True):
                    start = perf_counter()
                    result = path.accept(
                        db, sid, int(root), int(parent.task_id), proposal, resolve
                    )
                    elapsed = round(1000 * (perf_counter() - start), 3)
                    child = int(result["task_ids"][0])
                    assert db.execute(
                        "SELECT inputs FROM delegation_step WHERE task_id=%s", (child,)
                    ).fetchone() == ({"id": "00071"},)
                    assert db.execute(
                        "SELECT count(*) FROM selected_input WHERE target_id=%s",
                        (child,),
                    ).fetchone() == (int(name == "selected"),)
                    assert db.execute(
                        "SELECT source_id,source_attempt,phase FROM task_barrier WHERE target_id=%s",
                        (child,),
                    ).fetchall() == [(int(source.task_id), 1, "start_after")]
                    if index:
                        samples[name].append(elapsed)
    timings = {k: median(v) for k, v in samples.items()}
    emit(
        "admission",
        base=BASE,
        verified=21,
        warmup_groups=1,
        ms=samples,
        median_ms=timings,
        direct_ratio=round(timings["direct"] / timings["base"], 3),
        selected_ratio=round(timings["selected"] / timings["direct"], 3),
    )
    emit("PASS")


if __name__ == "__main__":
    with TemporaryDirectory(dir=Path(__file__).parent) as tmp:
        package = Path(tmp) / "baseline_batch"
        package.mkdir()
        for path in (ROOT / "app/team/batch").glob("*.py"):
            source = f"{BASE}:{path.relative_to(ROOT).as_posix()}"
            (package / path.name).write_bytes(
                subprocess.check_output(["git", "show", source], cwd=ROOT)
            )
        sys.path.insert(0, tmp)
        baseline = importlib.import_module(package.name)
        with members() as state:
            exercise(state, baseline)
