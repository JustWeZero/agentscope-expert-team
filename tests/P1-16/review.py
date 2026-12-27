"""Loopback-only manual review. Shut down with Ctrl+C to discard this database."""

import os
import time
from unittest.mock import patch

from lab import environment


if __name__ == "__main__":
    with (
        environment(f"review-{time.time_ns()}") as (url, _, _, _),
        patch.dict(os.environ, SETUP_KEY="", ALLOW_KEYLESS_SETUP="1"),
    ):
        print(f"P1-16 {url}  Disposable database. Use synthetic accounts only.", flush=True)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
