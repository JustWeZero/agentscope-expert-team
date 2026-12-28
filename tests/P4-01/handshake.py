"""Time a fresh loopback MCP session through initialize, without database access."""

import asyncio
import json
import os
import platform
import statistics
import subprocess
import sys
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-22")]
from protocol import endpoint


def tally(app, events):
    async def wrapper(scope, receive, send):
        if scope["type"] == "http":
            events.append(scope["method"])
        await app(scope, receive, send)
    return wrapper


async def run(side):
    if side == "base":
        from app.gateway.mcp.transport import session
    else:
        from app.connectors.security.network import connect, target

        def session(address, token):
            return connect(target(address), token, timeout=10)

    events = []
    calls = []
    samples = []
    with endpoint(calls, lambda app: tally(app, events)) as address, patch.dict(
        os.environ, AET_MCP_ENDPOINTS=address, AET_MCP_TARGETS="[]"
    ):
        for _ in range(8):
            start = perf_counter()
            async with session(address, "synthetic-loopback-credential") as client:
                samples.append(round((perf_counter() - start) * 1000, 3))
                assert client
        assert not calls and events == ["POST"] * 16
    print(json.dumps(dict(
        side=side, head=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        platform=platform.platform(), python=platform.python_version(),
        warmup_ms=samples[0], samples_ms=samples[1:], median_ms=statistics.median(samples[1:]),
        posts=len(events), business_calls=len(calls),
    )))


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1]))
