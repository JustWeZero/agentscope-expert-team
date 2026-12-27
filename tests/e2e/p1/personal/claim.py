"""Compete on one expired lease. Read the private DSN only through stdin."""

import json
import os
import sys
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from app.scheduler import queue
from contracts.worker import Offer


def compete():
    dsn, holder, offer = json.loads(input())
    with psycopg.connect(dsn, autocommit=True) as db:
        print(os.getpid(), flush=True)
        assert input() == "claim"
        ticket = queue.claim(
            db,
            UUID(holder),
            Offer.model_validate_json(json.dumps(offer)),
            timedelta(seconds=120),
        )
        print(ticket.model_dump_json() if ticket else "null")


if __name__ == "__main__":
    compete()
