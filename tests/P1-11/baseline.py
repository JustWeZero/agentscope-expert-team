"""Inventory and direct HTTP reference only. No equivalent gateway in da068d7."""

import asyncio
import hashlib
import json
import platform
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from uuid import uuid4

import httpx
from peer import MODEL, provider

HERE = Path(__file__).resolve().parent


def inventory():
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    dirs = ["app/models", "app/catalog/presets", "contracts/models"]
    print(
        json.dumps(
            {
                "utc": datetime.now(UTC).isoformat(),
                "head": head,
                "tracked": subprocess.check_output(
                    ["git", "ls-tree", "-r", "--name-only", head, "--", *dirs],
                    text=True,
                ).splitlines(),
                "host": platform.platform(),
                "python": platform.python_version(),
                "httpx": httpx.__version__,
                "concurrency": 1,
                "sources": {
                    p.name: hashlib.sha256(p.read_text("utf8").encode()).hexdigest()
                    for p in [HERE / "baseline.py", HERE / "peer.py"]
                },
            }
        )
    )


async def sample():
    raw = []
    with provider("A") as peer:
        for _ in range(5):
            key = str(uuid4())
            start = time.perf_counter_ns()
            async with (
                httpx.AsyncClient(trust_env=False) as client,
                client.stream(
                    "POST",
                    peer.endpoint,
                    json={
                        "model": MODEL,
                        "stream": True,
                        "stream_options": {"include_usage": True},
                        "messages": [{"role": "user", "content": "Reply OK."}],
                    },
                    headers={
                        "Authorization": "Bearer " + peer.secret,
                        "X-Client-Request-Id": key,
                    },
                ) as response,
            ):
                assert response.status_code == 200
                first = None
                async for line in response.aiter_lines():
                    if line.startswith("data:"):
                        if not first:
                            first = time.perf_counter_ns()
                        if line == "data: [DONE]":
                            break
                else:
                    raise AssertionError("missing terminal")
            end = time.perf_counter_ns()
            assert key == peer.book[-1]["gateway"] and peer.book[-1]["authorized"]
            raw.append((end - start) / 1e6)
            print(
                json.dumps(
                    {
                        "case": "direct_loopback_only",
                        "ns": [start, first, end],
                        "peer": peer.book[-1],
                    }
                )
            )
        assert len(peer.book) == 5
    print(
        json.dumps(
            {
                "case": "PASS",
                "direct_ms": [min(raw), median(raw), max(raw)],
                "requests": 5,
                "comparable_gateway": False,
            }
        )
    )


if __name__ == "__main__":
    inventory()
    asyncio.run(sample())
