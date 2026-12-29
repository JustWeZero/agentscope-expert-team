import asyncio
import json
import secrets
import sys
import time
from datetime import datetime, timedelta, timezone
from hmac import digest
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/e2e/external")]

from warehouse import warehouse

from app.connectors import catalog, security
from app.identity import Rejected
from app.jobs import callback, results, state
from app.storage import Scope, scoped
from contracts.callbacks import signing_input

ADMIN = Scope(1, 1, 1, 1)
OWNER = Scope(2, 1, 1, 2)
OUTSIDER = Scope(3, 1, 1, 3)
OTHER_SPACE = Scope(4, 1, 2, 2)


async def configure(db, peer, *, initially_shared=True):
    async with security.network.connect(security.target(peer.url), peer.token) as remote:
        report = await catalog.inspect_peer(remote)
    owner = None if initially_shared else OWNER.principal_id
    publisher = None if initially_shared else OWNER.scope_id
    credential = db.execute("SELECT nextval('mcp_credential_credential_id_seq')").fetchone()[0]
    security.Binding(1, 1, owner, credential, 1, peer.url, report["endpoint_fingerprint"]).insert(
        db, peer.token
    )
    draft = Jsonb(
        {
            "endpoint": peer.url,
            "credential_id": credential,
            "credential_version": 1,
            "timeout": 5,
            "capabilities": [{"tool": "transfer", "query": "status", "read": "read", "stop": "stop"}],
        }
    )
    (connection,) = db.execute(
        """INSERT INTO mcp_connection(org_id,workspace_id,scope_id,name,draft)
           VALUES(1,1,%s,%s,%s) RETURNING id""",
        (publisher, str(uuid4()), draft),
    ).fetchone()
    db.execute(
        """INSERT INTO mcp_publication(connection_id,version,org_id,workspace_id,scope_id,name,draft,report)
           VALUES(%s,1,1,1,%s,'test',%s,%s)""",
        (connection, publisher, draft, Jsonb(report)),
    )
    ref = dict(
        origin="shared" if initially_shared else "personal",
        id=str(connection),
        version=1,
        tool="transfer",
        fingerprint=report["tools"]["transfer"]["fingerprint"],
    )
    return ref, credential, report


def bind_agent(db, ref):
    with db.transaction():
        db.execute("""
            INSERT INTO agent_draft(scope_id,kind,create_key,create_hash)
              VALUES(2,'native',sha256('create'),sha256('draft'));
        """)
        db.execute(
            "INSERT INTO agent_draft_revision VALUES(2,1,1,'Job expert',%s)",
            (
                Jsonb(
                    {
                        "name": "Job expert",
                        "model": {"origin": "personal"},
                        "job_connection": ref,
                    }
                ),
            ),
        )
        db.execute("""
            INSERT INTO agent_binding(scope_id,resource_id,version,agent_id,revision,native_refs)
              SELECT 2,1,1,1,1,jsonb_object_agg(r.name,encode(v.content_hash,'hex'))
              FROM resource_version v JOIN resource r USING(scope_id,resource_id) WHERE r.kind='tool';
            INSERT INTO capability_expert_pin VALUES (2,1,1,'[]','[]');
            INSERT INTO native_binding(scope_id,resource_id,version,name,tool_id,tool_version)
              VALUES (2,1,1,'start_job',3,1),(2,1,1,'read_job',5,1);
        """)


def start(db, ref, credential, report):
    job_id = uuid4()
    (op,) = db.execute("""
        INSERT INTO intent(scope_id,task_id,business_key,request_hash,connection_id,connection_version,
                           remote_identity_version,credential_version,query_ref)
        VALUES (2,1,gen_random_uuid(),sha256('job'),4,1,gen_random_uuid(),gen_random_uuid(),gen_random_uuid())
        RETURNING operation_id
    """).fetchone()
    db.execute(
        """
        INSERT INTO external_job(scope_id,root_id,task_id,revision_no,attempt_no,reply_id,call_id,job_id,
             operation_id,connection_id,connection_version,ref,credential_id,credential_version,
             subject,endpoint_fingerprint,arguments,state)
        VALUES(2,1,1,1,1,'reply',%s,%s,%s,%s,1,%s,%s,1,%s,%s,%s,'sending')
    """,
        (
            str(job_id),
            job_id,
            op,
            int(ref["id"]),
            Jsonb(ref),
            credential,
            report["subject"],
            report["endpoint_fingerprint"],
            state.pack(job_id, "arguments", {"quantity": 12}),
        ),
    )
    return job_id, str(op)


def accept(db, job_id, op, remote_id):
    receipt = {"id": remote_id, "operation_id": op, "state": "accepted"}
    db.execute(
        """
        UPDATE external_job SET state='accepted',accepted_at=clock_timestamp(),
             deadline_at=clock_timestamp()+interval '2 minutes',next_poll_at=clock_timestamp()+interval '30 seconds',
             receipt_id=gen_random_uuid(),receipt=%s,remote_id=%s WHERE job_id=%s
    """,
        (state.pack(job_id, "receipt", receipt), Jsonb(remote_id), job_id),
    )


def test_signed_callback_and_result_lifecycle(database, monkeypatch):
    db, connect = database
    monkeypatch.setenv("AET_MASTER_KEY", secrets.token_hex(32))
    with warehouse("jobs") as peer:
        monkeypatch.setenv("AET_MCP_ENDPOINTS", peer.url)
        asyncio.run(exercise(db, connect, peer, monkeypatch))


async def exercise(db, connect, peer, monkeypatch):
    ref, credential, report = await configure(db, peer)
    bind_agent(db, ref)
    alternate, _, _ = await configure(db, peer, initially_shared=False)
    key, alternate_key = secrets.token_hex(32), secrets.token_hex(32)

    def configure_callbacks(authoritative):
        monkeypatch.setenv(
            "AET_JOB_CALLBACKS",
            json.dumps(
                {
                    f"{ref['id']}:1": {"secret": key, "authoritative": authoritative},
                    f"{alternate['id']}:1": {"secret": alternate_key},
                }
            ),
        )

    configure_callbacks(False)
    app = FastAPI()
    app.include_router(callback.routes(connect))

    @app.exception_handler(Rejected)
    async def reject(_: Request, exc: Rejected):
        return JSONResponse({"code": exc.code}, status_code=exc.status)

    def notify(
        op, remote_id, seq, *, signing_key=key, connection=ref["id"], timestamp=None, observation=None
    ):
        raw = json.dumps(
            dict(operation_id=op, remote_id=remote_id, sequence=seq, observation=observation)
        ).encode()
        timestamp = str(int(time.time()) if timestamp is None else timestamp)
        headers = {
            "X-Job-Timestamp": timestamp,
            "Content-Type": "application/json",
            "X-Job-Signature": digest(
                bytes.fromhex(signing_key), signing_input(connection, 1, timestamp, raw), "sha256"
            ).hex(),
        }
        return TestClient(app).post(f"/api/v1/job-callbacks/{connection}/1", content=raw, headers=headers)

    first, op = start(db, ref, credential, report)
    async with security.network.connect(security.target(peer.url), peer.token) as remote:
        response = await remote.invoke("transfer", {"operation_id": op, "quantity": 12})
    remote_id = response.structured_content["id"]
    old = int(time.time()) - 301
    assert notify(op, remote_id, 2, signing_key=alternate_key).status_code == 403
    assert notify(op, remote_id, 2, timestamp=old).status_code == 403
    assert notify(op, remote_id, 2, connection=alternate["id"], signing_key=alternate_key).status_code == 403
    assert notify(op, remote_id, 2.0).status_code == 422
    assert db.execute("SELECT hint_seq,state FROM external_job WHERE job_id=%s", (first,)).fetchone() == (
        0,
        "sending",
    )
    assert notify(op, remote_id, 2).status_code == 425
    assert notify(op, remote_id, 1).status_code == 425
    assert db.execute(
        "SELECT hint_seq,hint_remote_id FROM external_job WHERE job_id=%s", (first,)
    ).fetchone() == (2, remote_id)
    accept(db, first, op, remote_id)
    done = dict(operation_id=op, id=remote_id, state="succeeded")
    assert notify(op, 12, 3).status_code == 403
    assert notify(op, remote_id, 3, observation=done).status_code == 204
    assert notify(op, remote_id, 2).status_code == 204
    assert db.execute(
        """
        SELECT state,callback_seq,next_poll_at>=accepted_at+interval '2 seconds',
               next_poll_at<accepted_at+interval '10 seconds'
        FROM external_job WHERE job_id=%s
    """,
        (first,),
    ).fetchone() == ("accepted", 3, True, True)

    peer.complete(op)
    configure_callbacks(True)
    with connect() as poll_db:
        observation = await results.query(poll_db, OWNER, first)
        assert observation.state == "succeeded"

    def poll():
        with connect() as poll_db, scoped(poll_db, OWNER):
            return state.observe(poll_db, first, observation.state, observation.data)

    response, _ = await asyncio.gather(
        asyncio.to_thread(notify, op, remote_id, 4, observation=done),
        asyncio.to_thread(poll),
    )
    assert response.status_code == 204
    stored = db.execute("SELECT observation FROM external_job WHERE job_id=%s", (first,)).fetchone()[0]
    assert notify(op, remote_id, 5, observation=done).status_code == 204
    assert not poll()
    assert (
        db.execute("SELECT observation FROM external_job WHERE job_id=%s", (first,)).fetchone()[0] == stored
    )

    db.execute("UPDATE mcp_credential SET revoked_at=clock_timestamp() WHERE credential_id=%s", (credential,))
    fresh = peer.rotate()
    with connect() as user:
        with pytest.raises(Rejected, match="重新授权"):
            await results.read(user, OWNER, first)
        with pytest.raises(Rejected) as denied:
            await results.reauthorize(user, OUTSIDER, first, fresh)
        assert denied.value.code == "job_authorization_forbidden"
        fake = peer.rotate("wrong-account")
        with pytest.raises(Rejected):
            await results.reauthorize(user, ADMIN, first, fake)
        fresh = peer.rotate("warehouse-b")
        peer.fault("mismatch")
        with pytest.raises(Rejected):
            await results.reauthorize(user, ADMIN, first, fresh)
        peer.fault("ok")
        await results.reauthorize(user, ADMIN, first, fresh)
        monkeypatch.setenv("AET_MCP_ENDPOINTS", peer.url + "-different")
        calls = len(peer.events())
        with pytest.raises(Rejected):
            await results.reauthorize(user, ADMIN, first, fresh)
        assert len(peer.events()) == calls
        monkeypatch.setenv("AET_MCP_ENDPOINTS", peer.url)
        with pytest.raises(Rejected) as denied:
            await results.read(user, ADMIN, first)
        assert denied.value.status == 404

    async def fetch():
        with connect() as user:
            return await results.read(user, OWNER, first)

    peer.fault("drop")
    with pytest.raises(Rejected):
        await fetch()
    peer.fault("ok")
    a, b = await asyncio.gather(fetch(), fetch())
    assert a == b and json.loads(a["text"])["quantity"] == 12
    writes_and_reads = [event["tool"] for event in peer.events() if event["tool"] in {"transfer", "read"}]
    assert writes_and_reads == ["transfer", "read", "read"]
    assert (
        b"quantity"
        not in db.execute(
            "SELECT sealed FROM job_result_cache WHERE job_id=%s",
            (first,),
        ).fetchone()[0]
    )

    second, next_op = start(db, ref, credential, report)
    async with security.network.connect(security.target(peer.url), fresh) as remote:
        response = await remote.invoke("transfer", {"operation_id": next_op, "quantity": 13})
    other_id = response.structured_content["id"]
    accept(db, second, next_op, other_id)
    peer.complete(next_op)
    with connect() as user:
        await results.reauthorize(user, ADMIN, second, fresh)
        with scoped(user, OWNER):
            completed = datetime.now(timezone.utc)
            inline = "标题\n" + "仓储" * 6000
            assert state.observe(
                user,
                second,
                "succeeded",
                dict(
                    id=other_id,
                    operation_id=next_op,
                    state="succeeded",
                    result=inline,
                    completed_at=completed.isoformat(),
                    expires_at=(datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(),
                ),
            )
        assert db.execute("SELECT completed_at FROM external_job WHERE job_id=%s", (second,)).fetchone() == (
            completed,
        )
        assert await results.prefetch(user, OWNER, second)
        assert db.execute("SELECT read_at FROM external_job WHERE job_id=%s", (second,)).fetchone() == (None,)
        page = await results.read(user, OWNER, second)
        cursor = page["next_cursor"]
        assert page["text"] == inline[: results.PAGE_SIZE] and cursor
        for viewer, selected, status in (
            (OWNER, first, 422),
            (OTHER_SPACE, second, 404),
            (OUTSIDER, second, 404),
        ):
            with pytest.raises(Rejected) as denied:
                await results.read(user, viewer, selected, cursor=cursor)
            assert denied.value.status == status
        results.revoke(user, ADMIN, second)
        with pytest.raises(Rejected) as denied:
            await results.read(user, OWNER, second, cursor=cursor)
        assert denied.value.code == "job_reauthorization_required"
        await results.reauthorize(user, ADMIN, second, fresh)
        db.execute("UPDATE external_job SET result_version=2 WHERE job_id=%s", (second,))
        with pytest.raises(Rejected) as denied:
            await results.read(user, OWNER, second, cursor=cursor)
        assert denied.value.status == 422
