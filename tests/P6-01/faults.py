"""Run G02 crash and deletion cases under the current execution role."""

import os
import sys
from pathlib import Path
from uuid import uuid4

from psycopg import sql

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/P3-09/operations"))
from faults import emit, erase_race, lab, provision, scheduler, unresolved_cases

if __name__ == "__main__":
    with lab.cluster(False), lab.db() as owner:
        provision(owner)
        os.environ["TEST_P112_aet_runner"] = password = uuid4().hex
        owner.execute(
            sql.SQL("CREATE ROLE aet_runner LOGIN PASSWORD {}").format(
                sql.Literal(password)
            )
        )
        owner.execute((ROOT / "db/runner_grants.sql").read_text("utf-8"))
        # P3-09 predates external_job. P5 recovery reads it as aet_runner.
        import faults

        faults.scheduler = lambda role="aet_runner": scheduler(role)
        with scheduler("aet_runner") as db, scheduler("aet_tasks") as tasks:
            unresolved_cases(owner, db, tasks)
            erase_race(owner, db, tasks)
    emit("PASS", shutdown=True)
