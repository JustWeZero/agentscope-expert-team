"""A member publishes a verified model and an authenticated, read-only MCP tool."""

import asyncio
import json
import os
import secrets
import sys
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import psycopg
from mcp import types
from mcp.server.mcpserver import MCPServer
from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parents[4]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-23/server"), str(ROOT / "tests/P1-22")]
import dual
import integration
import protocol
from peer import Handler, peer

from app import runner
from app.catalog.presets import publish
from app.checkpoints import Store
from app.models import releases
from app.scheduler import queue
from app.storage import migrate, scoped
from app.tools import capabilities
from contracts.tools.mcp import ToolRef
from tests.migration_checks import migration_names

emit = dual.emit
TARGET = "local-vllm"
BASE = "settings/capabilities"
original_chat = Handler.chat


def application(state):
    server = MCPServer("P1 member records")

    @server.tool(annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False))
    def lookup(record_id: str) -> dict[str, str]:
        """Read a member's record number."""
        assert record_id == "fixture"
        step, = state.admin.execute(
            """SELECT c.step_no FROM tool_call c JOIN capability_dispatch d
               USING(scope_id,task_id,call_id) JOIN checkpoint k
               USING(scope_id,task_id,attempt_no,call_path,step_no)
               WHERE c.started_at IS NOT NULL AND c.finished_at IS NULL
                 AND c.input_hash=d.fingerprint AND d.result IS NULL"""
        ).fetchall()
        assert step == (1 + 2*len(state.numbers),)
        number = str(10_000_000 + secrets.randbelow(90_000_000))
        state.numbers.append(number)
        return {"number": number, "private_detail": state.sentinel}

    return server.streamable_http_app(stateless_http=True, json_response=True, host="127.0.0.1")


def chat(self, generation, text, call, stream):
    model = self.server
    body = model.book[-1]["body"]
    assert self.authorized() and stream and body["model"] == model.model
    assert [entry["function"]["name"] for entry in body["tools"]] == ["lookup"]
    outputs = [msg for msg in body["messages"] if msg["role"]=="tool"]
    assert len(outputs) == len(model.book)-1
    if outputs:
        assert outputs[-1]["tool_call_id"] == model.sent[-1]
        text = json.loads(outputs[-1]["content"])["value"]["number"]
    if len(outputs)<model.rounds:
        text = "正在查询。"
        call = dict(name="lookup", arguments='{"record_id":"fixture"}', call_id="call_"+uuid4().hex)
        model.sent.append(call["call_id"])
    else:
        call = None
    original_chat(self, generation, text, call, stream)


def post(user, path, data, status=200, **params):
    response = user.post(path, json=data, **params)
    assert response.status_code == status, (path, response.status_code, response.headers.get("x-request-id"))
    return response.json()


def setup(user, model, token, remote, db, publisher):
    account = post(user,"auth/register",integration.credentials("member"),201)
    personal, = [space for space in account["workspaces"] if space["kind"] == "personal"]
    account = post(user, "auth/workspace", {"workspace_id":personal["workspace_id"]})
    scope = integration.actor_scope(db,account)
    db.execute("INSERT INTO queue_policy VALUES (1,%s,true,20,20,'sandbox')", (scope.workspace_id,))
    access=dict(provider=TARGET, credential=model.secret)
    assert model.model in post(user, "models/discover", access)["models"]
    row = post(user, "models", access | {
        "model":model.model,"context_limit":model.context_limit,"protocol":"chat","temperature":0.0,
        "max_output_tokens":384,"stream":True,
    },201)
    path = "models/" + row["id"]
    revision = {"version": row["version"]}
    check = post(user, path + "/verify", revision)
    assert check["status"]=="verified", check["status"]
    released = post(user, path + "/publish", revision)
    assert released["status"] == "published"
    assert len(model.book)==2
    with scoped(db,scope):
        gateway, route = releases.published(db,scope,int(row["id"]),row["version"])
    post(user,"settings/variables",{
        "name":"MCP_TOKEN","scope":"personal","value":token,
        "grants":[{"workspace_id":account["workspace_id"],"host":"127.0.0.1"}],
    },201)
    preview=post(user,BASE+"/preview/remote",{"endpoint":remote})
    package=post(user,BASE+"/remote",{
        "name":"member-records","endpoint":remote,"fingerprint":preview["fingerprint"],
        "credential_variable":"MCP_TOKEN",
        "selected":[{"name":"lookup","load":"preload","fields":["number"]}],
    },201)
    active = post(user,BASE+"/"+package["package_id"]+"/publish",{"revision":1})
    tool=ToolRef(package_id=active["package_id"],version=active["active_version"],name="lookup",
        fingerprint=active["tools"][0]["fingerprint"])
    expert = publish(db,publisher,gateway.broker,route,context_limit=row["context_limit"])
    with scoped(db,scope):
        capabilities.bind_expert(db,scope,expert.resource_id,expert.version,(tool,))
        assert capabilities.expert_refs(db,scope,expert.resource_id,expert.version)==((tool,),())
    emit("bound",workspace=scope.workspace_id,model_id=row["id"],model_version=row["version"],
         verification_posts=len(model.book),tool=tool.model_dump(),expert=expert.resource_id,version=expert.version)
    return gateway, expert


@contextmanager
def fixture():
    token = secrets.token_hex(20)
    auth = {"required":False}
    state = SimpleNamespace(numbers=[],sentinel=secrets.token_hex(24))
    with (
        dual.storage["cluster"](),
        dual.storage["db"]() as admin,
        peer() as model,
        patch.object(protocol, "application", application),
        protocol.endpoint(state, integration.guarded(token, auth)) as remote,
    ):
        state.admin = admin
        installed = migrate.migrate(admin)
        assert installed == migration_names(migrate.MIGRATIONS)
        emit("schema",last=installed[-1],count=len(installed))
        dsn = make_conninfo(host="127.0.0.1", port=os.environ["TEST_PG"], dbname="postgres",
            user="postgres", password=os.environ["POSTGRES_PASSWORD"])
        web = dual.web
        identity = web["role"](admin,dsn,"aet_identity","identity_grants.sql")
        tasks = web["role"](admin,dsn,"aet_tasks","task_grants.sql")
        admin.execute("CREATE ROLE aet_scheduler")
        drive = web["role"](admin,dsn,"aet_runner","scheduler_grants.sql")
        for grant in ("checkpoint","model","runner"):
            admin.execute((ROOT / f"db/{grant}_grants.sql").read_text("utf8"))
        key = secrets.token_urlsafe(32)
        target=dict(id=TARGET,label="回环验证",base=model.base)
        with (
            patch.dict(os.environ, TASK_DATABASE_URL=tasks,TASK_ADMISSION_OPEN="1", AET_MASTER_KEY=secrets.token_hex(32),
                       AET_MODEL_TARGETS=json.dumps([target]),AET_MCP_ENDPOINTS=remote,OPENBLAS_NUM_THREADS="1"),
            web["setup_lab"].server(identity,key) as url,
            web["client"](url) as owner,
            web["client"](url) as member,
            psycopg.connect(drive,autocommit=True) as worker,
        ):
            user=post(owner,"auth/setup",integration.credentials("owner")|{"setup_key":key},201)
            publisher = integration.actor_scope(admin,user)
            gateway, expert=setup(member,model,token,remote,admin,publisher)
            state.db,state.dsn,state.gateway,state.expert=worker,drive,gateway,expert
            state.user,state.model=member,model
            state.store=Store(dual.storage["client"](),os.environ["TEST_P112_BUCKET"])
            auth["required"]=True
            with patch.object(Handler,"chat",chat):
                yield state


def submit(state, rounds):
    model=state.model
    model.book.clear()
    model.sent,model.rounds=[],rounds
    state.numbers.clear()
    holder=dual.slot(state.admin)
    result=post(state.user,"tasks",{
        "command":"submit","message":"查询指定记录并只返回最后一次的八位编号。",
        "resource_id":str(state.expert.resource_id),"version":state.expert.version},
        headers={"Idempotency-Key":uuid4().hex})
    path="conversations/"+result["conversation_id"]
    state.path=path
    state.before=state.user.get(path).json()
    offer=queue.scan(state.db,holder)
    assert offer and offer.message.binding_ref==state.expert.binding_ref
    state.task_id=int(offer.message.task_id)
    ticket=queue.claim(state.db,holder,offer,timedelta(seconds=120))
    assert ticket and queue.apply(state.db,holder,ticket,"start")
    return ticket


def run(state,ticket):
    with integration.agent_process(state.db,ticket) as guest:
        outcome=asyncio.run(runner.execute(guest,state.db,state.gateway,state.store,ticket))
        assert outcome=="done",outcome


def check(state):
    final=state.user.get(state.path).json()
    assert final["state"]=="done" and final["answer"]==state.numbers[-1]
    assert len(state.numbers)==state.model.rounds and len(state.model.book)==len(state.numbers)+1
    assert state.sentinel not in str(final) + str(state.model.book)
    emit("done",task=state.task_id,numbers=state.numbers,posts=len(state.model.book),answer=final["answer"])


if __name__=="__main__":
    with fixture() as state:
        run(state,submit(state,1))
        check(state)
