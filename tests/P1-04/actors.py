import multiprocessing as mp
import os
import traceback

import psycopg
from protocol import act, batch, claim, deliver, scan, sweep


def worker(pipe, gate, cfg, name):
    with psycopg.connect(**cfg, autocommit=True, application_name=name) as c:
        pipe.send((os.getpid(), c.info.backend_pid))
        while True:
            req = pipe.recv()
            if req is None:
                return
            op, *args = req
            try:
                if op == "scan":
                    answer = scan(c, name, *args)
                elif op == "pause":
                    c.execute("commit")
                    pipe.send("paused")
                    if not gate.wait(15):
                        raise TimeoutError("pause")
                    answer = "resumed"
                elif op in ("begin", "rollback", "commit"):
                    c.execute(op)
                    answer = op
                elif op == "pause_idle":
                    pipe.send("paused")
                    if not gate.wait(15):
                        raise TimeoutError("pause")
                    answer = "resumed"
                else:
                    with c.transaction():
                        if op == "claim":
                            answer = claim(c, name, *args)
                        elif op == "batch":
                            answer = batch(c, name, *args)
                        elif op == "deliver":
                            answer = deliver(c, *args)
                        elif op == "sweep":
                            answer = sweep(c)
                        elif op == "act":
                            answer = act(c, *args)
                        else:
                            raise ValueError(op)
                pipe.send(answer)
            except Exception:
                pipe.send({"error": traceback.format_exc()})
                raise


class Actor:
    def __init__(self, cfg, name):
        ctx = mp.get_context("spawn")
        self.name = name
        self.pipe, child = ctx.Pipe()
        self.gate = ctx.Event()
        self.process = ctx.Process(
            target=worker, args=(child, self.gate, cfg, name), daemon=True
        )
        self.process.start()
        child.close()
        self.pid, self.dbpid = self.read()

    def read(self):
        if not self.pipe.poll(12):
            raise TimeoutError(self.name)
        value = self.pipe.recv()
        if isinstance(value, dict) and "error" in value:
            raise RuntimeError(value["error"])
        return value

    def send(self, *request):
        self.pipe.send(request)

    def __call__(self, *request):
        self.send(*request)
        return self.read()

    def resume(self):
        self.gate.set()
        answer = self.read()
        self.gate.clear()
        if answer != "resumed":
            raise ValueError(answer)

    def close(self):
        self.gate.set()
        if self.process.is_alive():
            self.pipe.send(None)
        self.process.join(5)
        if self.process.exitcode != 0:
            raise RuntimeError((self.name, self.process.exitcode))
