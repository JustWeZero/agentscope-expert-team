"""Run an explicitly enabled probe. No model or user content is involved."""

import argparse
import os
from datetime import UTC, datetime
from threading import Event

import httpx

from app.worker import Worker
from contracts.worker import Ticket


def probe(ticket: Ticket, cancelled: Event) -> None:
    offer = ticket.offer
    print(
        datetime.now(UTC).isoformat(),
        "probe",
        ticket.holder,
        offer.message.task_id,
        offer.lease_epoch,
        flush=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--probe", action="store_true", required=True)
    parser.add_argument("--url", required=True, help="Private scheduler URL")
    args = parser.parse_args()
    key = os.environ.get("WORKER_KEY")
    if not key:
        parser.error("WORKER_KEY is required")
    try:
        with Worker(args.url, key) as worker:
            worker.run(probe)
    except (httpx.HTTPError, ValueError):
        raise SystemExit("Scheduler request failed. Worker stopped.") from None


if __name__ == "__main__":
    main()
