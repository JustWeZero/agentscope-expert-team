import os
import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from unittest.mock import patch
from app import runner, tools
from app.scheduler import queue
from deploy.runner import guest


class Objects(dict):
    bucket = "memory"

    def __init__(self):
        self.client = self

    def head_bucket(self, **kw):
        assert kw["Bucket"] == self.bucket

    def put(self, key, body):
        assert key not in self
        self[key] = body

    def get(self, key, digest, size):
        data = self[key]
        assert len(data) == size and sha256(data).hexdigest() == digest
        return data


def drive(db, owner, ticket, gateway, *, tamper=False, expected_reads=0):
    class Pool:
        holder = owner
        hello = {"interval": 10}

        def call(self, action, **args):
            if action == "open":
                return 1, None
            if action == "release":
                return
            if action == "renew":
                assert queue.apply(db, owner, ticket, "renew")
                return
            args.pop("handle")
            value = executor.submit(dispatch, {"op": action, **args}).result()
            if tamper and action == "complete":
                value["event"]["tool_calls"][0]["input"] = (
                    '{"object_id":"other","field":"short"}'
                )
            return value

    def serve(report, delegate):
        nonlocal dispatch
        dispatch = delegate
        assert report["agentscope"] == "2.0.13"
        state = asyncio.run(runner.execute(Pool(), db, gateway, Objects(), ticket))
        assert state == ("invalid_candidate" if tamper else "done"), state

    dispatch = None
    with (
        ThreadPoolExecutor(1) as executor,
        patch.object(guest, "usage", dict),
        patch.object(guest, "serve", serve),
        patch.dict(os.environ, OPENBLAS_NUM_THREADS="1"),
        patch.object(tools, "lookup", wraps=tools.lookup) as reads,
    ):
        guest.agent_session({})
        assert reads.call_count == expected_reads
