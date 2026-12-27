"""Compare one already admitted slot with the original isolated pool, at concurrency one."""

import json
import time
from statistics import median

from isolation import FILE, bound, encoded, open_box, record
from lab_env import ARCH, HERE, OUT, Actor, emit, inventory, lab, scheduler, terminal


def sample(w, ticket, i):
    payload = f"{i:016x}".encode().ljust(65536, b".")
    t0 = time.perf_counter_ns()
    handle, cold = open_box(w, ticket)
    t1 = time.perf_counter_ns()
    pin = record(w, handle, payload)
    saved = OUT / f"input-{i}.json"
    content = w.call("read", handle=handle, path=FILE)
    saved.write_text(json.dumps({"data": content, "pin": pin}), encoding="ascii")
    w.call("release", handle=handle)
    assert not inventory(f"old-removed-{i}")
    t2 = time.perf_counter_ns()
    obj = json.loads(saved.read_text("ascii"))
    t3 = time.perf_counter_ns()
    fresh, rebuilt = open_box(w, ticket, **obj)
    t4 = time.perf_counter_ns()
    restored = rebuilt["restored"]
    assert cold["cid"] != rebuilt["cid"] and fresh["allocation"] != handle["allocation"]
    assert (
        restored["sha256"] == pin["sha256"]
        and restored["bytes"] == 65536
        and restored["head"] == encoded(payload[:16])
    )
    assert 0 < restored["memory_peak_B"] <= 96 * 1024**2 and restored["cpu_us"] > 0
    assert w.call("read", handle=fresh, path=FILE) == encoded(payload)
    assert w.call("finish", handle=fresh)
    assert not inventory(f"complete-{i}")
    values = {
        "cold_ms": (t1 - t0) / 1e6,
        "recovery_ms": (t4 - t2) / 1e6,
        "launch_ms": rebuilt["launch_ns"] / 1e6,
        "read_ms": (t3 - t2) / 1e6,
        "memory_peak_B": restored["memory_peak_B"],
        "cpu_us": restored["cpu_us"],
        "pids": restored["pids"],
    }
    emit(
        "sandbox_sample",
        index=i,
        ns=[t0, t1, t2, t3, t4],
        pin=pin,
        copy_json_B=saved.stat().st_size,
        old=cold,
        new=rebuilt,
        **values,
    )
    saved.unlink()
    return values


def summary(rows):
    return {
        k: [min(v), median(v), max(v)] for k in rows[0] if (v := [r[k] for r in rows])
    }


def performance(db, service, user):
    assert lab.ARCH == ARCH
    path = (
        HERE.parent
        / "P1-02"
        / ("amd64-first.jsonl" if ARCH == "amd64" else "arm64-emulated.jsonl")
    )
    archived = next(
        r["min_median_max"]
        for r in map(json.loads, path.read_text("utf8").splitlines())
        if r["case"] == "summary" and r["mode"] == "pool"
    )
    native = []
    baseline = []
    with scheduler(service, 90, 30) as login, Actor(login) as w:
        for i in range(1, 6):
            baseline.append(lab.sample("pool", i))
            ticket = bound(db, w, user.submit(f"performance-{i}"))
            native.append(sample(w, ticket, i))
        terminal(db, "performance")
    actual = summary(native)
    original = summary(baseline)
    ratios = {k: actual[k][1] / original[k][1] for k in ("cold_ms", "recovery_ms")}
    emit(
        "comparison",
        count=len(native),
        historical=archived,
        paired_baseline=original,
        candidate=actual,
        ratios=ratios,
    )
    assert max(ratios.values()) <= 1.2
