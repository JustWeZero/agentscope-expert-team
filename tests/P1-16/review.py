"""Loopback-only manual review. Stop via Ctrl+C or the printed stop file."""

import os
import time
from unittest.mock import patch

if __name__ == "__main__":
    name = f"review-{time.time_ns()}"
    os.environ["AET_SESSION_COOKIE"] = f"aet_{name}"
    from lab import OUT, environment

    stop = OUT / f"{name}.stop"
    with (
        environment(name, workspace_review=True) as (url, _, _, _),
        patch.dict(os.environ, SETUP_KEY="", ALLOW_KEYLESS_SETUP="1"),
    ):
        print(f"P1-16 {url}  Disposable database. Use synthetic accounts only.", flush=True)
        print(f"Compare workspaces after signing in: {url}/spaces.html", flush=True)
        print(f"Stop: New-Item -ItemType File -Path '{stop}'", flush=True)
        try:
            while not stop.is_file():
                time.sleep(1)
        except KeyboardInterrupt:
            pass
