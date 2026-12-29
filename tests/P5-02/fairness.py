import asyncio
import io
import itertools
import json
import logging
import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, Thread, local
from time import monotonic, perf_counter_ns, sleep

from psycopg.conninfo import make_conninfo

ROOT = Path(os.getenv("AET_TEST_SOURCE_ROOT", Path(__file__).resolve().parents[2])).resolve()
sys.path[:0] = [
    str(ROOT),
    str(ROOT / "docs/verification/p4"),
    *(str(ROOT / "tests" / part) for part in ("P5-01", "P5", "e2e/external")),
]

from entries import business, members, publish, request, submit, targets
from jobs import begin
from processes import emit, environment, scheduler
from warehouse import Handler, Warehouse

from app.jobs.submit import start
from contracts.agents import ConnectionRef


@contextmanager
def slow_warehouse():
    with (
        TemporaryDirectory() as folder,
        closing(sqlite3.connect(Path(folder) / "warehouse.sqlite", isolation_level=None)) as control,
    ):
        filename = Path(folder) / "warehouse.sqlite"
        control.execute("PRAGMA journal_mode=WAL")
        peer = Warehouse(control, "jobs")
        peer.query_windows = {}
        peer.transfer_replies = {}
        guard = Lock()
        clients = local()

        class Server(ThreadingHTTPServer):
            @property
            def db(self):
                return clients.db

        class SlowStatus(Handler):
            def setup(self):
                super().setup()
                clients.db = sqlite3.connect(filename, timeout=10)

            def finish(self):
                try:
                    super().finish()
                finally:
                    clients.db.close()

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                rpc = json.loads(body)
                self.rfile = io.BytesIO(body)
                params = rpc.get("params", {})
                tool = params.get("name")
                if tool == "transfer":
                    super().do_POST()
                    peer.transfer_replies[params["arguments"]["operation_id"]] = perf_counter_ns()
                    return
                if tool != "status":
                    return super().do_POST()
                operation = params["arguments"]["operation_id"]
                window = [perf_counter_ns(), None]
                with guard:
                    peer.query_windows.setdefault(operation, []).append(window)
                try:
                    sleep(1.2)
                    return super().do_POST()
                finally:
                    with guard:
                        window[1] = perf_counter_ns()

        with Server(("127.0.0.1", 0), SlowStatus) as server:
            peer.url = f"http://127.0.0.1:{server.server_port}/mcp"
            remote = Thread(target=server.serve_forever, daemon=True)
            remote.start()
            try:
                yield peer
            finally:
                server.shutdown()
                remote.join(5)


def configure(state, peer):
    user = state.user
    identity = request(user, "auth/me")
    (personal,) = [w["workspace_id"] for w in identity["workspaces"] if w["kind"] == "personal"]
    spaces = [state.public, personal]
    state.admin.execute(
        "UPDATE queue_policy SET run_limit=1 WHERE workspace_id=ANY(%s::bigint[])",
        (spaces,),
    )
    turns = []
    for workspace in spaces:
        request(user, "auth/workspace", {"workspace_id": workspace})
        if workspace == personal:
            (model,) = [m for m in request(user, "models")["models"] if m["status"] == "published"]
            state.model_ref = {
                "origin": "personal",
                "id": model["id"],
                "version": model["version"],
            }
        ref = publish(user, peer, name="独立轮询仓库", mode="jobs")
        turn = begin(state, ref)
        target = {
            "mode": "mention",
            "resource_id": turn.msg.resource_id,
            "version": turn.msg.version,
        }
        _, waiting = submit(user, target, "排队中的模型请求。")
        turns.append((workspace, turn, ConnectionRef.model_validate(ref), waiting["root_id"]))
    return turns


def saturated(state, turns):
    capacity = state.admin.execute(
        """SELECT p.workspace_id::text,p.run_limit,count(l.holder)
           FROM queue_policy p JOIN active_leases l USING(org_id,workspace_id)
           WHERE p.workspace_id=ANY(%s::bigint[]) GROUP BY p.workspace_id,p.run_limit ORDER BY p.workspace_id""",
        ([workspace for workspace, *_ in turns],),
    ).fetchall()
    assert {workspace: (limit, active) for workspace, limit, active in capacity} == {
        workspace: (1, 1) for workspace, *_ in turns
    }
    queued = state.admin.execute(
        """SELECT DISTINCT t.root_id::text FROM scheduler_candidates s
           JOIN task t USING(scope_id,task_id) WHERE s.action='dispatch'
             AND t.root_id=ANY(%s::bigint[]) AND t.state='ready'""",
        ([queued for _, _, _, queued in turns],),
    ).fetchall()
    assert {root for (root,) in queued} == {root for _, _, _, root in turns}
    return capacity


def meter_scheduler(state):
    state.admin.execute("""
        CREATE TABLE fairness_claim(workspace_id bigint, scheduler text, at timestamptz);
        CREATE FUNCTION meter_fairness() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
          SET search_path=pg_catalog AS $$
        BEGIN
            INSERT INTO public.fairness_claim VALUES(
                NEW.last_workspace,current_setting('p5.scheduler',true),clock_timestamp());
            RETURN NULL;
        END $$;
        CREATE TRIGGER fairness_claim AFTER UPDATE OF last_workspace ON job_rotation
          FOR EACH ROW EXECUTE FUNCTION meter_fairness();
        CREATE TABLE fairness_query(operation_id bigint, accepted_at timestamptz, started_at timestamptz);
        CREATE FUNCTION meter_query() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
          SET search_path=pg_catalog AS $$
        BEGIN
            INSERT INTO public.fairness_query
            SELECT operation_id,accepted_at,NEW.last_started FROM public.external_job
            WHERE connection_id=NEW.connection_id AND poll_token IS NOT NULL AND state IN ('accepted','running');
            RETURN NULL;
        END $$;
        CREATE TRIGGER fairness_query AFTER UPDATE OF last_started ON job_connector
          FOR EACH ROW EXECUTE FUNCTION meter_query();
    """)


def wait_for(condition, label, limit=25):
    until = monotonic() + limit
    while not (result := condition()):
        assert monotonic() < until, label
        sleep(0.05)
    return result


async def start_jobs(turns):
    handles = {}
    for offset, (workspace, turn, ref, _) in enumerate(turns):
        for ordinal in range(3 - offset):
            started = perf_counter_ns()
            handle = await start(
                turn,
                ref,
                {"quantity": ordinal + 1},
                reply_id="p5-fairness",
                call_id=f"job-{ordinal}",
                step_no=1,
            )
            handles[handle["operation_id"]] = {
                "workspace": workspace,
                "connection": ref.id,
                "handle_ms": (perf_counter_ns() - started) / 1_000_000,
                "job_id": handle["job_id"],
            }
    return handles


def observations(state):
    return {
        str(operation): (status, accepted_ns, count)
        for operation, status, accepted_ns, count in state.admin.execute(
            """SELECT operation_id,state,(extract(epoch FROM accepted_at)*1000000000)::bigint,
                      poll_count FROM external_job"""
        )
    }


def analyze(state, handles, peer):
    starts_by_connection = {}
    first_delays, windows = [], {}
    for operation, job in handles.items():
        history = peer.query_windows[operation]
        assert all(end is not None for _, end in history), history
        starts_by_connection.setdefault(job["connection"], []).extend(history)
        first_delays.append((history[0][0] - peer.transfer_replies[operation]) / 1_000_000)
        windows[operation] = history
    gaps = [
        (next_start - previous_start) / 1_000_000
        for items in starts_by_connection.values()
        for (previous_start, _), (next_start, _) in zip(sorted(items), sorted(items)[1:])
    ]
    for items in starts_by_connection.values():
        ordered = sorted(items)
        assert all(left_end <= right_start for (_, left_end), (right_start, _) in itertools.pairwise(ordered))

    all_windows = sorted(
        (started, ended, handles[operation]["workspace"])
        for operation, items in windows.items()
        for started, ended in items
    )
    assert any(
        start_b < end_a and space_b != space_a
        for i, (_, end_a, space_a) in enumerate(all_windows)
        for start_b, _, space_b in all_windows[i + 1 :]
    ), all_windows
    transfers = [
        event["arguments"]["operation_id"] for event in business(peer) if event["tool"] == "transfer"
    ]
    assert len(transfers) == 5 and set(transfers) == set(handles), transfers
    admitted = state.admin.execute(
        """SELECT operation_id,min(extract(epoch FROM started_at-accepted_at)*1000)
           FROM fairness_query GROUP BY operation_id ORDER BY operation_id"""
    ).fetchall()
    assert {str(op) for op, _ in admitted} == set(handles)
    emit(
        "P5-02 timings",
        handles=handles,
        first_query_ms=first_delays,
        same_connection_query_gap_ms=gaps,
        remote_query_windows_ns=windows,
        submitted_once=transfers,
        first_query_admission_ms={str(op): float(delay) for op, delay in admitted},
        measured_at=datetime.now(UTC),
    )

    assert min(delay for _, delay in admitted) >= 2000, admitted
    assert min(first_delays) >= 2000, first_delays
    assert min(gaps) >= 1000, gaps


def scenario():
    with members() as state, slow_warehouse() as peer, targets(peer):
        turns = configure(state, peer)
        meter_scheduler(state)
        env = environment(state)
        capacity = saturated(state, turns)
        emit("P5-02 saturated", capacity=capacity)
        with (
            scheduler(
                env
                | {"JOB_DATABASE_URL": make_conninfo(env["JOB_DATABASE_URL"], options="-c p5.scheduler=one")}
            ) as one,
            scheduler(
                env
                | {"JOB_DATABASE_URL": make_conninfo(env["JOB_DATABASE_URL"], options="-c p5.scheduler=two")}
            ) as two,
        ):
            assert one.offer() is None and two.offer() is None
            handles = asyncio.run(start_jobs(turns))
            initial_events = state.admin.execute(
                "SELECT (SELECT count(*) FROM event), (SELECT count(*) FROM outbox)"
            ).fetchone()
            initial_posts = len(state.model.book)

            def all_running():
                rows = observations(state)
                return rows if len(rows) == 5 and all(row[0] == "running" for row in rows.values()) else None

            wait_for(all_running, "A job had no running observation")
            assert saturated(state, turns) == capacity
            assert (
                state.admin.execute(
                    "SELECT (SELECT count(*) FROM event), (SELECT count(*) FROM outbox)"
                ).fetchone()
                == initial_events
            )
            assert len(state.model.book) == initial_posts
            assert one.offer() is None and two.offer() is None

            expired = next(iter(handles))
            state.admin.execute(
                "UPDATE external_job SET deadline_at=clock_timestamp() WHERE operation_id=%s",
                (int(expired),),
            )
            for operation in reversed(handles):
                if operation != expired:
                    peer.complete(operation)

            def final():
                rows = observations(state)
                return (
                    rows
                    if all(
                        info[0] == ("timed_out" if operation == expired else "succeeded")
                        for operation, info in rows.items()
                    )
                    else None
                )

            end = wait_for(final, "Independent expiration or completion did not settle")
            wait_for(
                lambda: all(end is not None for items in peer.query_windows.values() for _, end in items),
                "MCP query response still active",
            )
            audit = state.admin.execute(
                "SELECT workspace_id,scheduler,at FROM fairness_claim ORDER BY at"
            ).fetchall()
            assert {str(workspace) for workspace, _, _ in audit} == {workspace for workspace, *_ in turns}
            assert {worker for _, worker, _ in audit} <= {"one", "two"}
            assert len({workspace for workspace, _, _ in audit[:2]}) == 2, audit
            emit("P5-02 rotation", claims=audit)
            analyze(state, handles, peer)
            emit("P5-02 PASS", final=end, rotation=audit, model_posts_during_queries=0)


if __name__ == "__main__":
    logging.disable(logging.INFO)
    scenario()
