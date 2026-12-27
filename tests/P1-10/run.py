"""Live P1-10 acceptance. Never read project credentials or manual deployment state."""

import traceback
from contextlib import closing
from pathlib import Path

from faults import crash, gate, runtime_loss, scheduler_loss, takeover, watchdog
from isolation import matrix, protocol
from lab_env import OUT, User, emit, final, lab, live, scheduler, sources, start
from performance import performance
from upgrade import upgrade


def workflow(db, dsn):
    upgrade(db, dsn)
    watchdog()
    fixture = live.fixture
    accounts = fixture.seed(db, emit)
    auth = fixture.role(db, dsn, "aet_identity", "identity_grants.sql", emit)
    tasks = fixture.role(db, dsn, "aet_tasks", "task_grants.sql", emit)
    service = live.dispatch["scheduler_role"](db, dsn, tasks, emit)
    db.execute("INSERT INTO queue_policy VALUES(1,1,true,16,3,'sandbox')")
    with live.control(auth, tasks, emit) as base:
        a, b = User(base, accounts, "owner"), User(base, accounts, "member")
        with closing(a.client), closing(b.client):
            with scheduler(service, 120, 25) as login, lab.receiver() as address:
                protocol(db, login, a)
                matrix(db, login, a, b, address)
                gate(db, login, a)
            takeover(db, service, a)
            crash(db, service, a)
            runtime_loss(db, service, a)
            scheduler_loss(db, service, a)
            performance(db, service, a)


if __name__ == "__main__":
    versions = start()
    try:
        with live.database(OUT, emit) as (db, dsn):
            workflow(db, dsn)
        assert sources() == versions
    except BaseException as exc:
        emit(
            "failure",
            error=type(exc).__name__,
            location=[
                (Path(f.filename).name, f.lineno, f.name)
                for f in traceback.extract_tb(exc.__traceback__)
            ],
        )
        raise
    finally:
        final()
    emit("PASS", shutdown=True)
