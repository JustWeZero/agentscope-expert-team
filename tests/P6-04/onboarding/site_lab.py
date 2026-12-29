"""Disposable Compose installation, with the same TLS provider as P6-02."""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, os.getenv("AET_FIXTURES", str(ROOT / "tests/P6-02")))
os.environ.setdefault("AET_PORT", "18564")
os.environ.setdefault("AET_VERSION", "p6.0")
import startup

startup.OUT = ROOT / ".runtime/p6" / os.getenv("AET_ONBOARDING_RUN", "onboarding")
startup.SITE = startup.OUT / "site"
import lab
from startup import BASE, OUT, SITE, compose, run, sql

__all__ = ["BASE", "OUT", "SITE", "compose", "run", "sql"]


if __name__ == "__main__":
    startup.prepare()
    print(startup.launch(), flush=True)
    lab.fixture()
    print("TLS fixture ready", BASE, flush=True)
