import multiprocessing as mp
import os
import time
from contextlib import contextmanager

import psycopg
from operation import advance
from protocol import claim, scan

EXITS = {"before_send": 71, "after_gate": 72, "disconnected": 73, "before_commit": 74}


def execute(pipe, cfg, port, task, owner):
    with pipe, psycopg.connect(**cfg, autocommit=True, application_name=owner) as db:
        if owner == "A":
            with db.transaction():
                lease = claim(db, owner, task, task, ttl=0.8)
        else:
            lease = scan(db, owner, task, task, 1)["rows"][0]
        pipe.send(dict(lease, pid=os.getpid(), backend=db.info.backend_pid))
        sequence = 0
        while (cut := pipe.recv()) != "stop":
            sequence += 1
            request_id = f"{task}-{owner}-{sequence}"
            start = time.perf_counter_ns()

            def checkpoint(point, response=None, *, cut=cut, start=start):
                if point != cut:
                    return
                elapsed = round((time.perf_counter_ns() - start) / 1e6, 3)
                state = db.execute(
                    """SELECT t.state, o.phase FROM task t JOIN operation o ON o.task_id=t.id
                       WHERE t.id=%s""",
                    (task,),
                ).fetchone()
                pipe.send(
                    {
                        "crash": point,
                        "inside": state,
                        "response": response,
                        "elapsed_ms": elapsed,
                    }
                )
                os._exit(EXITS[point])

            result = advance(db, port, lease["key"], request_id, checkpoint)
            result["elapsed_ms"] = round((time.perf_counter_ns() - start) / 1e6, 3)
            pipe.send(result)


class Worker:
    def __init__(self, pipe, process):
        self.pipe = pipe
        self.process = process
        self.lease = self.receive()

    def receive(self):
        if not self.pipe.poll(18):
            raise TimeoutError("worker did not respond")
        return self.pipe.recv()

    def step(self, cut=None):
        self.pipe.send(cut)
        result = self.receive()
        if cut:
            self.process.join(5)
            if self.process.exitcode != EXITS[cut]:
                raise AssertionError((cut, self.process.exitcode))
            result["exit"] = self.process.exitcode
        return result


@contextmanager
def worker(cfg, port, task, owner):
    ctx = mp.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=execute, args=(child, cfg, port, task, owner))
    proc.start()
    child.close()
    try:
        with parent:
            yield Worker(parent, proc)
            if proc.is_alive():
                parent.send("stop")
                proc.join(5)
                if proc.exitcode != 0:
                    raise RuntimeError(f"worker {owner} exited with {proc.exitcode}")
    finally:
        if proc.is_alive():
            proc.terminate()
            proc.join()
        proc.close()
