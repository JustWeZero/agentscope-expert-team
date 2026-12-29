import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import secrets
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
import pytest

from test_callback_results import ROOT, OWNER, OUTSIDER, OTHER_SPACE, bind_agent, start, warehouse

from app.connectors import capabilities, catalog, mcp, security
from app.identity import Rejected
from app.jobs import adopt, cancel, poll, state
from app.operations import Binding, Operation
from app.operations import repair
from app.storage import scoped
from contracts.agents import ConnectionRef
from contracts.jobs import Status


async def publish(db, peer, *, can_cancel=True):
    async with security.network.connect(security.target(peer.url), peer.token) as remote:
        report = await catalog.inspect_peer(remote)
    credential = db.execute("SELECT nextval('mcp_credential_credential_id_seq')").fetchone()[0]
    security.Binding(
        1, 1, OWNER.principal_id, credential, 1, peer.url, report["endpoint_fingerprint"]
    ).insert(
        db,
        peer.token,
    )
    draft = {
        "endpoint": peer.url,
        "credential_id": credential,
        "credential_version": 1,
        "timeout": 5,
        "capabilities": [
            {
                "tool": "transfer",
                "fields": ["quantity"],
                "query": "status",
                "read": "read",
                "stop": "stop" if can_cancel else None,
            }
        ],
    }
    (connection,) = db.execute(
        """INSERT INTO mcp_connection(org_id,workspace_id,scope_id,name,draft)
           VALUES(1,1,2,%s,%s) RETURNING id""",
        (str(uuid4()), Jsonb(draft)),
    ).fetchone()
    db.execute(
        """INSERT INTO mcp_publication(connection_id,version,org_id,workspace_id,scope_id,name,draft,report)
           VALUES(%s,1,1,1,2,'test',%s,%s)""",
        (connection, Jsonb(draft), Jsonb(report)),
    )
    ref = dict(
        origin="personal",
        id=str(connection),
        version=1,
        tool="transfer",
        fingerprint=report["tools"]["transfer"]["fingerprint"],
    )
    return ref, credential, report


def install_controls(db):
    if db.execute("SELECT to_regclass('mcp_job_receipt')").fetchone()[0] is None:
        db.execute((ROOT / ".runtime/d.sql").read_text("utf-8-sig"))
        db.execute((ROOT / ".runtime/d-tasks.sql").read_text("utf-8-sig"))


def client(connect):
    def identity(_db, request):
        scope = {"outside": OUTSIDER, "elsewhere": OTHER_SPACE}.get(
            request.headers.get("x-test-member"), OWNER
        )
        return SimpleNamespace(scope=scope)

    app = FastAPI()
    for module in (cancel, adopt, repair):
        app.include_router(module.routes(connect, identity))

    @app.exception_handler(Rejected)
    def reject(_request: Request, error: Rejected):
        return JSONResponse({"code": error.code}, status_code=error.status)

    return TestClient(app)


def original_operation(db, task, oid, observation, reply="root"):
    with db.transaction():
        db.execute("SET LOCAL session_replication_role=replica")
        db.execute(
            "INSERT INTO step VALUES (2,%s,1,%s,1,sha256('job')) ON CONFLICT DO NOTHING", (task, reply)
        )
        columns = "scope_id,task_id,business_key,operation_id,attempt_no,call_path,step_no"
        db.execute(
            f"""INSERT INTO operation({columns},connection_id,connection_version,remote_identity_version,
                    credential_version,query_ref,queryable,observation,marked_at)
                SELECT scope_id,task_id,business_key,operation_id,1,%s,1,connection_id,connection_version,
                    remote_identity_version,credential_version,query_ref,true,%s,clock_timestamp()
                FROM intent WHERE operation_id=%s""",
            (reply, observation, oid),
        )
    key, digest, *binding = db.execute(
        """SELECT business_key,request_hash,connection_id,connection_version,remote_identity_version,
                  credential_version,query_ref FROM intent WHERE operation_id=%s""",
        (oid,),
    ).fetchone()
    return Operation(OWNER, task, key, oid, digest, Binding(*binding))


async def transfer(db, ref, oid):
    ref = ConnectionRef.model_validate(ref)
    with scoped(db, OWNER):
        cap = mcp.resolve(db, OWNER, ref)
    payload = await mcp.invoke(
        db,
        OWNER,
        ref,
        {"quantity": 12},
        authorize=lambda: None,
        operation_id=str(oid),
    )
    return cap, payload


def seed(db, ref, credential, report, *, sibling=True):
    if sibling:
        job, oid = start(db, ref, credential, report)
        return job, int(oid)
    job = uuid4()
    oid = db.execute(
        """INSERT INTO intent(scope_id,task_id,business_key,request_hash,connection_id,connection_version,
                              remote_identity_version,credential_version,query_ref)
           VALUES(2,1,gen_random_uuid(),sha256('job'),4,1,gen_random_uuid(),gen_random_uuid(),gen_random_uuid())
           RETURNING operation_id""",
    ).fetchone()[0]
    db.execute(
        """INSERT INTO external_job(scope_id,root_id,task_id,revision_no,attempt_no,reply_id,call_id,job_id,
                operation_id,connection_id,connection_version,ref,credential_id,credential_version,
                subject,endpoint_fingerprint,arguments,state)
           VALUES(2,1,1,1,1,%s,%s,%s,%s,%s,1,%s,%s,1,%s,%s,%s,'sending')""",
        (
            str(job),
            str(job),
            job,
            oid,
            int(ref["id"]),
            Jsonb(ref),
            credential,
            report["subject"],
            report["endpoint_fingerprint"],
            state.pack(job, "arguments", {"quantity": 12}),
        ),
    )
    return job, oid


def seed_live(db, ref, credential, report, *, sibling=True):
    job, oid = seed(db, ref, credential, report, sibling=sibling)
    original_operation(db, 1, int(oid), "accepted")
    _, proof = asyncio.run(transfer(db, ref, oid))
    db.execute(
        """UPDATE external_job SET state='accepted',accepted_at=clock_timestamp(),
               deadline_at=clock_timestamp()+interval '2 minutes',next_poll_at=statement_timestamp()+interval '1 minute',
               receipt_id=gen_random_uuid(),receipt=%s,remote_id=%s WHERE job_id=%s""",
        (state.pack(job, "receipt", proof), Jsonb(proof["id"]), job),
    )
    return job, str(oid), proof


def test_stop_cancel_late_and_batch(database, monkeypatch):
    db, connect = database
    install_controls(db)
    monkeypatch.setenv("AET_MASTER_KEY", secrets.token_hex(32))
    with warehouse("jobs") as peer:
        monkeypatch.setenv("AET_MCP_ENDPOINTS", peer.url)
        ref, credential, report = asyncio.run(publish(db, peer))
        bind_agent(db, ref)
        first, first_op, first_proof = seed_live(db, ref, credential, report)
        second, _, _ = seed_live(db, ref, credential, report)
        without, other_credential, other_report = asyncio.run(publish(db, peer, can_cancel=False))
        third, _, _ = seed_live(db, without, other_credential, other_report)
        http = client(connect)

        listing = http.get("/api/v1/jobs?root_id=1")
        assert listing.status_code == 200, listing.text
        assert len(listing.json()["jobs"]) == 3
        assert all(job["result_version"] == 1 for job in listing.json()["jobs"])
        assert http.get("/api/v1/jobs", headers={"x-test-member": "outside"}).json()["jobs"] == []
        assert http.post(f"/api/v1/jobs/{third}/cancel").status_code == 409
        pending = http.post(f"/api/v1/jobs/{first}/repair")
        assert pending.status_code == 409 and pending.json()["code"] == "batch_pending", pending.text
        stopped = http.post(f"/api/v1/jobs/{first}/stop")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["state"] == "stopped"
        assert stopped.json()["completed_at"] is None
        assert http.post(f"/api/v1/jobs/{first}/stop").json() == stopped.json()
        assert not db.execute("SELECT 1 FROM job_poll_candidates WHERE job_id=%s", (first,)).fetchone()
        assert (
            db.execute("SELECT state FROM external_job WHERE job_id=%s", (second,)).fetchone()[0]
            == "accepted"
        )
        with ThreadPoolExecutor(max_workers=2) as workers:
            requests = list(workers.map(lambda _: http.post(f"/api/v1/jobs/{second}/cancel"), range(2)))
        assert [r.status_code for r in requests] == [200, 200], [r.text for r in requests]
        result = http.post(f"/api/v1/jobs/{second}/cancel")
        assert result.status_code == 200, result.text
        assert result.json()["cancel_state"] == "requested"
        assert result.json()["state"] == "accepted"
        assert http.post(f"/api/v1/jobs/{second}/cancel").json() == result.json()
        assert [e["tool"] for e in peer.events()].count("stop") == 1

        overdue, overdue_op, overdue_proof = seed_live(db, ref, credential, report, sibling=False)
        deadline = db.execute(
            "UPDATE external_job SET deadline_at=clock_timestamp()-interval '1 second' "
            "WHERE job_id=%s RETURNING deadline_at",
            (overdue,),
        ).fetchone()[0]
        assert poll.expire(db, poll.Candidate(overdue, OWNER, int(ref["id"]), deadline))
        peer.complete(overdue_op)
        expired = http.post(f"/api/v1/jobs/{overdue}/repair").json()
        assert expired["state"] == "succeeded"
        snapshot = http.get("/api/v1/jobs?root_id=1").json()
        (after_deadline,) = [job for job in snapshot["jobs"] if job["job_id"] == str(overdue)]
        assert after_deadline["state"] == "timed_out" and after_deadline["late_state"] == "succeeded"
        assert after_deadline["completed_at"] is None

        interrupted, interrupted_op = seed(db, ref, credential, report, sibling=False)
        original_operation(db, 1, interrupted_op, "sending")
        peer.fault("drop")
        with pytest.raises(capabilities.ResultUnknown):
            asyncio.run(transfer(db, ref, interrupted_op))
        peer.fault("ok")
        repaired = http.post(f"/api/v1/jobs/{interrupted}/repair")
        assert repaired.status_code == 200, repaired.text
        restored = repaired.json()
        assert restored["job_id"] == str(interrupted) and restored["receipt_id"]
        assert http.post(f"/api/v1/jobs/{interrupted}/repair").json() == restored
        assert (
            sum(
                e["tool"] == "transfer" and e["arguments"]["operation_id"] == str(interrupted_op)
                for e in peer.events()
            )
            == 1
        )
        peer.db.execute("UPDATE jobs SET state='remote_cancelled' WHERE op=?", (str(interrupted_op),))
        assert http.post(f"/api/v1/jobs/{interrupted}/repair").json()["state"] == "remote_cancelled"

        db.execute("UPDATE root_task SET state='cancelled',stop_epoch=stop_epoch+1 WHERE root_id=1")
        peer.complete(first_op)
        with scoped(db, OWNER):
            proof = Status.from_reply(first_proof | {"state": "succeeded"}, first_op, first_proof["id"])
            assert cancel.reconcile_late(db, first, proof)
            assert not cancel.reconcile_late(db, first, proof)
        assert db.execute(
            "SELECT state,late_state FROM external_job WHERE job_id=%s", (first,)
        ).fetchone() == (
            "stopped",
            "succeeded",
        )
        assert db.execute("SELECT state FROM root_task WHERE root_id=1").fetchone()[0] == "cancelled"
        assert (
            db.execute("SELECT state FROM external_job WHERE job_id=%s", (second,)).fetchone()[0] == "stopped"
        )


def test_ordinary_mcp_receipt_adoption(database, monkeypatch):
    db, connect = database
    install_controls(db)
    monkeypatch.setenv("AET_MASTER_KEY", secrets.token_hex(32))
    with warehouse("jobs") as peer:
        monkeypatch.setenv("AET_MCP_ENDPOINTS", peer.url)
        ref, credential, report = asyncio.run(publish(db, peer))
        with db.transaction():
            db.execute("INSERT INTO root_task(scope_id,conversation_id) VALUES (2,1)")
            db.execute(
                "INSERT INTO revision(scope_id,root_id,revision_no,input_hash) VALUES (2,2,1,sha256('input'))"
            )
            db.execute(
                """INSERT INTO agent_draft(scope_id,kind,create_key,create_hash)
                   VALUES (2,'external',sha256('external'),sha256('draft'))""",
            )
            agent_id = db.execute(
                "SELECT agent_id FROM agent_draft WHERE create_key=sha256('external')"
            ).fetchone()[0]
            resource_id = db.execute(
                "INSERT INTO resource(scope_id,kind,name) VALUES (2,'agent','external') RETURNING resource_id",
            ).fetchone()[0]
            db.execute(
                "INSERT INTO resource_version VALUES (2,%s,1,sha256('external'),gen_random_uuid(),NULL)",
                (resource_id,),
            )
            db.execute(
                "INSERT INTO agent_draft_revision VALUES(2,%s,1,'External',%s)",
                (agent_id, Jsonb({"name": "External", "connection": ref})),
            )
            db.execute(
                "INSERT INTO agent_publication(scope_id,agent_id,version,source_revision,name,resource_id) "
                "VALUES(2,%s,1,1,'External',%s)",
                (agent_id, resource_id),
            )
            db.execute(
                "INSERT INTO mcp_expert VALUES (2,%s,1,'External',%s,NULL,false)", (resource_id, Jsonb(ref))
            )
            task = db.execute(
                """INSERT INTO task(scope_id,root_id,revision_no,resource_id,version)
                   VALUES(2,2,1,%s,1) RETURNING task_id""",
                (resource_id,),
            ).fetchone()[0]
            db.execute("INSERT INTO attempt(scope_id,task_id,attempt_no) VALUES(2,%s,1)", (task,))
        oid = db.execute(
            """INSERT INTO intent(scope_id,task_id,business_key,request_hash,connection_id,connection_version,
                                  remote_identity_version,credential_version,query_ref)
               VALUES (2,%s,gen_random_uuid(),%s,4,1,gen_random_uuid(),gen_random_uuid(),gen_random_uuid())
               RETURNING operation_id""",
            (task, sha256(b'{"quantity": 12}').digest()),
        ).fetchone()[0]
        operation = original_operation(db, task, oid, "sending")
        receipt_id = uuid4()
        db.execute(
            """INSERT INTO mcp_trace(scope_id,task_id,operation_id,root_id,revision_no,conversation_id,
                   resource_id,version,ref,credential_id,credential_version,subject,endpoint_fingerprint,sources)
               VALUES(2,%s,%s,2,1,1,%s,1,%s,%s,1,%s,%s,'{}')""",
            (
                task,
                oid,
                resource_id,
                Jsonb(ref),
                credential,
                report["subject"],
                report["endpoint_fingerprint"],
            ),
        )
        db.execute(
            "INSERT INTO mcp_invocation VALUES(2,%s,1,%s,1,%s,NULL)",
            (task, receipt_id, operation.request_hash),
        )
        cap, proof = asyncio.run(transfer(db, ref, oid))
        with scoped(db, OWNER):
            assert adopt.save(db, operation, cap, {"quantity": 12}, receipt_id, proof) == receipt_id
            assert adopt.save(db, operation, cap, {"quantity": 12}, receipt_id, proof) == receipt_id
            db.execute("UPDATE operation SET observation='accepted' WHERE operation_id=%s", (oid,))
        http = client(connect)
        available = http.get("/api/v1/jobs/receipts?root_id=2")
        assert available.status_code == 200, available.text
        (entry,) = available.json()["receipts"]
        body = {key: value for key, value in entry.items() if key != "saved_at"}
        assert body["receipt_id"] == str(receipt_id)
        assert http.post("/api/v1/jobs/adopt", json={"id": proof["id"]}).status_code == 422
        assert http.post("/api/v1/jobs/adopt", json=body | {"revision_no": 2}).status_code == 404
        assert (
            http.post("/api/v1/jobs/adopt", headers={"x-test-member": "elsewhere"}, json=body).status_code
            == 404
        )
        adopted = http.post("/api/v1/jobs/adopt", json=body)
        assert adopted.status_code == 200, adopted.text
        assert http.post("/api/v1/jobs/adopt", json=body).json() == adopted.json()
        assert http.get("/api/v1/jobs/receipts?root_id=2").json()["receipts"] == []
        assert (
            db.execute("SELECT count(*) FROM external_job WHERE operation_id=%s", (oid,)).fetchone()[0] == 1
        )
        assert [e["tool"] for e in peer.events()].count("transfer") == 1
        sealed = db.execute(
            "SELECT sealed FROM mcp_job_receipt WHERE receipt_id=%s", (receipt_id,)
        ).fetchone()[0]
        assert proof["id"].encode() not in sealed
