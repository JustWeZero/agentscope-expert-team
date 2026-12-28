"""An isolated runner process. Only its private pipe receives the test database handle."""

import json
import os
import sys
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P3-04/server")]
from budget import sandbox_run
from app.checkpoints import Store
from app.models.broker import Broker
from app.models.gateway import Gateway
from contracts.worker import Ticket

sys.path.insert(0, str(ROOT / "tests/P1-03"))
from cluster import client


if __name__ == "__main__":
    data = json.load(sys.stdin)
    ticket = Ticket.model_validate_json(json.dumps(data["ticket"]))
    store = Store(client(), os.environ["TEST_P112_BUCKET"])
    with psycopg.connect(data["dsn"], autocommit=True) as db:
        sandbox_run(
            None,
            db,
            Gateway(Broker("live", [])),
            store,
            ticket.offer.message.root_id,
            data["outcome"],
            claimed=ticket,
            external=data.get("external", False),
        )
    print(
        json.dumps(
            dict(
                pid=os.getpid(),
                task=ticket.offer.message.task_id,
                epoch=ticket.offer.lease_epoch,
                outcome=data["outcome"],
                released=True,
            )
        )
    )
