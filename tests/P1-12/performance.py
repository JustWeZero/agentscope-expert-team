"""Interleave the real P1-03 reuse path and production publication. One task at a time."""

import os
import random
import runpy
import statistics
import time
from hashlib import sha256

import psycopg
from lab import ROOT, emit, task_ticket
from storage import audit, context, store

from app.checkpoints import Checkpoints


def prototype(db, trial, legacy, objects):
    job = f"r{trial}r"
    db.execute("INSERT INTO job(id) VALUES(%s)", (job,))
    previous = {}
    totals = [0.0, 0.0]
    for n in range(1, 5):
        files = legacy["dataset"](n)
        objects.stats.clear()
        start = time.perf_counter_ns()
        previous = legacy["save"](db, objects, job, n, files, previous)
        split = time.perf_counter_ns()
        writes = dict(objects.stats)
        objects.stats.clear()
        step, _, restored = legacy["load"](db, objects, job)
        end = time.perf_counter_ns()
        assert (
            step == n
            and restored == files
            and writes["get"] == objects.stats["get"] == 5
        )
        totals[0] += (split - start) / 1e6
        totals[1] += (end - split) / 1e6
        emit(
            "sample",
            source="P1-03",
            trial=trial,
            step=n,
            ns=[start, split, end],
            save=writes,
            restore=dict(objects.stats),
        )
    return totals


def candidate(control, conn, trial, fixed, objects, log):
    ticket = task_ticket(control)
    cp = Checkpoints(conn, ticket.holder, ticket, objects)
    totals = [0.0, 0.0]
    for n in range(1, 5):
        files = {"fixed": fixed, "empty": b"", "same.txt": bytes([n]) * 16384}
        state = context(n)
        log.clear()
        pre = time.perf_counter_ns()
        assert cp.begin(n, sha256(bytes([n])).digest())
        begin = list(log)
        log.clear()
        cpu = time.process_time_ns()
        assert cp.save(n, files, state)
        split = time.perf_counter_ns()
        saved = list(log)
        log.clear()
        result = cp.restore()
        end = time.perf_counter_ns()
        cpu = time.process_time_ns() - cpu
        clocks = cp.timings
        assert result.step == n and result.files == files and result.state == state
        assert sum(row[0] == "GetObject" for row in saved) == len(log) == 5
        assert all(row[0] == "GetObject" for row in log)
        assert sum(row[0] == "PutObject" for row in saved) == (5 if n == 1 else 3)
        totals[0] += (split - clocks["start_ns"]) / 1e6
        totals[1] += (end - split) / 1e6
        emit(
            "sample",
            source="P1-12",
            trial=trial,
            step=n,
            begin_ns=pre,
            clocks=clocks,
            split_ns=split,
            done_ns=end,
            cpu_ns=cpu,
            uploaded=sum(r[4] for r in saved if r[0] == "PutObject"),
            validated=sum(r[4] for r in saved if r[0] == "GetObject"),
            restored=sum(r[4] for r in log),
            begin_access=begin,
            save_access=saved,
            restore_access=log,
        )
    data = audit(control, ticket, f"perf-{trial}")
    assert [bool(r[12]) for r in data] == [True, True, True, False]
    return totals


def summary(values):
    return [
        [min(seq), statistics.median(seq), max(seq)]
        for seq in zip(*values, strict=True)
    ]


def samples(control, conn):
    legacy = runpy.run_path(str(ROOT / "tests/P1-03/run.py"))
    old = legacy["Store"]()
    old.s.create_bucket(Bucket=legacy["BUCKET"])
    control.execute("CREATE DATABASE p112_prototype")
    fixed = random.Random(103).randbytes(1048576)
    assert legacy["dataset"](1)["fixed"] == fixed
    log = []
    objects = store(log)
    totals = {"P1-03": [], "P1-12": []}
    with psycopg.connect(
        host="127.0.0.1",
        port=os.environ["TEST_PG"],
        user="postgres",
        password=os.environ["POSTGRES_PASSWORD"],
        dbname="p112_prototype",
        autocommit=True,
    ) as proto:
        proto.execute(legacy["DDL"])
        for trial in range(5):
            for source in list(totals)[:: 1 if trial % 2 == 0 else -1]:
                if source == "P1-03":
                    row = prototype(proto, trial, legacy, old)
                else:
                    row = candidate(control, conn, trial, fixed, objects, log)
                totals[source].append(row)
    summary_ms = {key: summary(value) for key, value in totals.items()}
    ratio = [
        x[1] / y[1]
        for x, y in zip(summary_ms["P1-12"], summary_ms["P1-03"], strict=True)
    ]
    emit(
        "comparison",
        trials_ms=totals,
        save_restore_ms=summary_ms,
        ratios=ratio,
        duplicate_actions=0,
        concurrency=1,
        max_parallel_get=5,
    )
    assert ratio[1] <= 1.2, ratio
