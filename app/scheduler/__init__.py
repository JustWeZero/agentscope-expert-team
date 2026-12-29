"""Private dispatch API. Run uvicorn app.scheduler:factory --factory."""

import asyncio
import logging
import os
import secrets
from contextlib import asynccontextmanager
from datetime import timedelta
from hashlib import sha256
from queue import Empty, Full, LifoQueue
from threading import Event, Thread
from typing import Annotated
from uuid import UUID, uuid4

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError

from app.scheduler import queue
from contracts.worker import Hello, Offer, SandboxGrant, Ticket, Welcome

log = logging.getLogger("uvicorn.error")


def _body(model):
    async def parse(request: Request):
        try:
            return model.model_validate_json(await request.body())
        except ValidationError:
            raise HTTPException(422, "invalid worker message") from None

    return parse


def _bearer(
    auth: Annotated[HTTPAuthorizationCredentials, Depends(HTTPBearer())],
) -> str:
    return auth.credentials


def create_app(
    dsn: str,
    key: str,
    *,
    sandbox_key: str | None = None,
    health: float = 15,
    lease: float = 30,
    job_dsn: str | None = None,
) -> FastAPI:
    ttl = timedelta(seconds=health)
    duration = timedelta(seconds=lease)
    if not dsn.strip() or not key.strip() or min(ttl, duration) <= timedelta():
        raise ValueError("Missing scheduler configuration or invalid duration")
    if sandbox_key and sandbox_key.strip() == key.strip():
        raise ValueError("Sandbox and probe keys must be distinct")
    keys = {"probe": key, "sandbox": sandbox_key}
    interval = min(health, lease) / 3
    idle_checks: LifoQueue[psycopg.Connection] = LifoQueue(maxsize=4)

    def connect():
        return psycopg.connect(
            dsn, autocommit=True, application_name="aet-scheduler", connect_timeout=3
        )

    def sweep(stop: Event):
        from app.waits import resume

        while not stop.is_set():
            try:
                with connect() as db:
                    while not stop.is_set():
                        queue.consume_cancels(db)
                        queue.expire_budgets(db)
                        resume.scan(db)
                        db.execute(
                            "DELETE FROM executor WHERE expires_at<=clock_timestamp()"
                        )
                        stop.wait(0.25)
            except psycopg.Error as exc:
                log.warning(
                    "Scheduler scan failed (%s)", exc.sqlstate or type(exc).__name__
                )
                stop.wait(1)

    @asynccontextmanager
    async def lifespan(app):
        stop = Event()
        thread = Thread(target=sweep, args=(stop,), daemon=True)
        thread.start()
        try:
            async with asyncio.TaskGroup() as group:
                if job_dsn:
                    from app.scheduler import query
                    from app.jobs.prefetch import sweep_cache

                    def job_connect():
                        return psycopg.connect(job_dsn, autocommit=True, application_name="aet-jobs", connect_timeout=3)

                    jobs = [group.create_task(service(job_connect)) for service in (query.run, sweep_cache)]
                try:
                    yield
                finally:
                    if job_dsn:
                        for task in jobs:
                            task.cancel()
        finally:
            stop.set()
            thread.join(5)
            while not idle_checks.empty():
                idle_checks.get_nowait().close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/hello")
    def hello(
        body: Annotated[Hello, Depends(_body(Hello))],
        secret: Annotated[str, Depends(_bearer)],
    ) -> Welcome:
        expected = keys[body.isolation]
        if (
            not expected
            or not expected.strip()
            or not secrets.compare_digest(secret.encode(), expected.encode())
        ):
            raise HTTPException(401)
        token = secrets.token_urlsafe(32)
        holder = uuid4()
        with connect() as db, db.transaction():
            if body.isolation == "sandbox":
                db.execute(
                    """DELETE FROM executor WHERE pool_id=%s AND slot_id=%s
                       AND expires_at<=clock_timestamp()""",
                    (body.pool_id, body.slot_id),
                )
            registered = db.execute(
                """INSERT INTO executor(holder,token_hash,v,capability,isolation,expires_at,pool_id,slot_id,agent_ready)
                   VALUES (%s,%s,%s,%s,%s,clock_timestamp()+%s,%s,%s,%s)
                   ON CONFLICT (pool_id,slot_id) DO NOTHING""",
                (
                    holder,
                    sha256(token.encode()).digest(),
                    body.v,
                    body.capability,
                    body.isolation,
                    ttl,
                    body.pool_id,
                    body.slot_id,
                    body.agent_ready,
                ),
            ).rowcount
            if not registered:
                raise HTTPException(409, "slot already registered")
        return Welcome(holder=holder, token=token, interval=interval)

    def authenticate(db: psycopg.Connection, token: str) -> UUID:
        row = db.execute(
            """SELECT holder FROM executor WHERE token_hash=%s
               AND expires_at>clock_timestamp() AND v=1 AND capability='direct'
               AND isolation IN ('probe','sandbox')""",
            (sha256(token.encode()).digest(),),
        ).fetchone()
        if not row:
            raise HTTPException(401)
        return row[0]

    def session(token: Annotated[str, Depends(_bearer)]):
        with connect() as db:
            yield db, authenticate(db, token)

    Session = Annotated[tuple[psycopg.Connection, UUID], Depends(session)]
    Reply = Annotated[Ticket, Depends(_body(Ticket))]

    @app.post("/heartbeat")
    def heartbeat(client: Session) -> bool:
        db, holder = client
        with db.transaction():
            db.execute(
                "SELECT holder FROM executor WHERE holder=%s FOR UPDATE", (holder,)
            )
            return bool(
                db.execute(
                    """UPDATE executor SET expires_at=clock_timestamp()+%s
                   WHERE holder=%s AND expires_at>clock_timestamp()""",
                    (ttl, holder),
                ).rowcount
            )

    @app.post("/retire")
    def retire(client: Session) -> bool:
        db, holder = client
        return bool(
            db.execute("DELETE FROM executor WHERE holder=%s", (holder,)).rowcount
        )

    @app.post("/offer")
    def offer(client: Session, wait: bool = False) -> Offer | None:
        db, holder = client
        if wait:
            db.execute("LISTEN aet_queue")
        result = queue.scan(db, holder)
        if wait and result is None:
            for _ in db.notifies(timeout=min(0.25, interval), stop_after=1):
                break
            result = queue.scan(db, holder)
        return result

    @app.post("/claim")
    def claim(
        body: Annotated[Offer, Depends(_body(Offer))], client: Session
    ) -> Ticket | None:
        db, holder = client
        return queue.claim(db, holder, body, duration)

    @app.post("/start")
    def start(body: Reply, client: Session) -> bool:
        return queue.apply(*client, body, "start")

    @app.post("/renew")
    def renew(body: Reply, client: Session) -> bool:
        return queue.apply(*client, body, "renew")

    @app.post("/sandbox/check")
    def check(
        body: Reply, token: Annotated[str, Depends(_bearer)]
    ) -> SandboxGrant | None:
        # This high-frequency endpoint never issues LISTEN. Only reuse idle
        # connections, never sessions, scopes, lease decisions or transactions.
        try:
            db = idle_checks.get_nowait()
        except Empty:
            db = connect()
        try:
            grant = queue.check(db, authenticate(db, token), body)
            if db.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                raise RuntimeError("unfinished sandbox check transaction")
        except BaseException:
            db.close()
            raise
        try:
            idle_checks.put_nowait(db)
        except Full:
            db.close()
        return grant

    @app.post("/finish")
    def finish(body: Reply, client: Session) -> bool:
        return queue.apply(*client, body, "finish")

    return app


def factory() -> FastAPI:
    return create_app(
        os.environ["SCHEDULER_DATABASE_URL"],
        os.environ["WORKER_KEY"],
        sandbox_key=os.environ.get("SANDBOX_KEY"),
        job_dsn=os.environ.get("JOB_DATABASE_URL"),
    )
