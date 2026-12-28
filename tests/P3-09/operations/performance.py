"""Alternate recovery builds against one committed send marker and one empty HTTP ledger."""

import subprocess
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from faults import (
    ROOT,
    Turn,
    emit,
    interrupted,
    lab,
    recovery,
    scheduler,
    service,
    takeover,
    writes,
)

BASE = "c6cb071"


def original(tmp, name, source):
    path = Path(tmp) / f"{name}.py"
    path.write_bytes(
        subprocess.check_output(["git", "show", f"{BASE}:{source}"], cwd=ROOT)
    )
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def main():
    with TemporaryDirectory() as tmp, lab.cluster(False), lab.db() as owner:
        before = original(tmp, "base_recovery", "app/runner/recovery/__init__.py")
        before.operations = original(tmp, "base_ledger", "app/operations/__init__.py")
        pairs = ((BASE, before), ("candidate", recovery))
        lab.install(owner)
        with scheduler() as db, service({}) as peer:
            ticket, op, payload = interrupted(owner, db, queryable=True)
            writes.kill_at("after", ticket, op, payload, peer.port)
            next_ticket = takeover(owner, db, op)
            turn = Turn(db, next_ticket.holder, next_ticket, None)
            assert turn.epoch > 1 and turn.msg.attempt_no == 2
            samples = {label: [] for label, _ in pairs}
            for i in range(6):
                for label, impl in pairs if i % 2 == 0 else reversed(pairs):
                    http = []

                    def lookup(original, http=http, impl=impl):
                        assert original.operation_id == op.operation_id
                        start = perf_counter_ns()
                        outcome = writes.wire(peer.port, original)
                        http.append((perf_counter_ns() - start) / 1e6)
                        assert outcome.observation == "unknown"
                        return impl.operations.Evidence(original, "unknown")

                    start = perf_counter_ns()
                    try:
                        impl.restore(turn, None, None, None, None, lookup)
                    except impl.UnknownOperation:
                        elapsed = (perf_counter_ns() - start) / 1e6
                    else:
                        raise AssertionError("recovery resumed without a receipt")
                    assert len(http) == 1
                    if i:
                        samples[label].append((round(elapsed, 3), round(http[0], 3)))
            audit = peer.audit()
            assert len(audit["requests"]) == 12 and not audit["postings"]
            assert all(
                (r["method"], r["status"], r["op_id"])
                == ("GET", 404, str(op.operation_id))
                for r in audit["requests"]
            )
            assert not owner.execute(
                "SELECT 1 FROM checkpoint UNION ALL SELECT 1 FROM model_call"
            ).fetchone()
            for label, values in samples.items():
                elapsed, http = zip(*values, strict=True)
                emit(
                    "recovery",
                    label=label,
                    samples_ms=values,
                    median_ms=median(elapsed),
                    http_median_ms=median(http),
                    attempt=turn.msg.attempt_no,
                    epoch=turn.epoch,
                    stored_objects=0,
                    read_bytes=0,
                    posts=0,
                    gets=len(values),
                )
    emit("PASS", shutdown=True)


if __name__ == "__main__":
    main()
