"""Compare child queue timing on the same released native supervisor and one candidate."""

import sys
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tests/P3-06"))
from decisions import create, drive, emit, members, rows, step, submit, supervisor


def measure(state):
    create(state)
    ref = dict(origin="personal", id=state.aid, version=1)
    selection = supervisor(state, ref, team={"mode": "autonomous"})
    times = []
    for _ in range(5):
        root, _ = submit(state, selection)
        drive(state, root, dict(action="delegate", **step("乙仓", ref)), "waiting")
        (parent, _), (child, status) = rows(state, root)
        assert status == "ready"
        drive(state, root, "乙仓实有12件")
        drive(state, root, "12件", resumed=True)
        assert rows(state, root) == [(parent, "done"), (child, "done")]
        [(elapsed,)] = state.admin.execute(
            """SELECT extract(epoch FROM claimed_at-eligible_at)*1000
               FROM scheduler_dispatch_timing WHERE task_id=%s""",
            (child,),
        ).fetchall()
        times.append(round(float(elapsed), 3))
    emit("native_delegation", eligible_to_claim_ms=times, median_ms=median(times))


if __name__ == "__main__":
    with members() as state:
        measure(state)
