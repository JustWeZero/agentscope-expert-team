"""Check sample completeness and compute four-step medians from a replay."""

import json
import sys
from pathlib import Path
from statistics import median

root = Path(__file__).parent
rows = [
    json.loads(line)
    for line in (root / sys.argv[1]).read_text(encoding="utf-8-sig").splitlines()
]
assert rows[-1]["case"] == "pass"
for backend in ("rustfs", "local"):
    for mode in ("full", "reuse"):
        times = []
        sizes = set()
        for trial in range(5):
            batch = [
                r
                for r in rows
                if r["case"] == "sample"
                and (r["backend"], r["mode"], r["trial"]) == (backend, mode, trial)
            ]
            assert [r["step"] for r in batch] == [1, 2, 3, 4]
            times.append([sum(r[k] for r in batch) for k in ("save_ms", "restore_ms")])
            sizes.add(
                (
                    sum(r["save"]["uploaded"] for r in batch),
                    batch[-1]["stored"],
                    batch[-1]["objects"],
                    sum(r["save"]["put"] for r in batch),
                    sum(r["save"]["get"] for r in batch),
                    sum(r["restore"]["get"] for r in batch),
                    sum(r["restore"]["downloaded"] for r in batch),
                )
            )
        assert len(sizes) == 1
        print(
            backend,
            mode,
            sizes.pop(),
            [round(median(t), 3) for t in zip(*times, strict=True)],
        )
