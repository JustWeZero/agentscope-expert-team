"""Run the production MCP adapter and runner against an authenticated loopback service."""

import asyncio
import base64
import json
import os
import secrets
import subprocess
import sys
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

import psycopg
import pytest
from agentscope.message import TextBlock, ToolCallBlock
from agentscope.model import ChatResponse
from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-21"), str(ROOT / "tests/P1-18")]
from cross_revocation import check, credentials, environment, lab, record
from protocol import endpoint
from variables import actor_scope, pending_fixture, worker

from app.catalog.presets import publish
from app.models.broker import Broker, Connection
from app.models.gateway import Gateway
from app.runner import execute
from app.scheduler import queue
from app.storage import scoped
from app.tools import capabilities
from contracts.tools.mcp import SkillRef, ToolRef

URL = "settings/capabilities"


class Objects(dict):
    bucket = "fixture"

    def __init__(self):
        self.client = self

    def head_bucket(self, *, Bucket):
        assert Bucket == self.bucket

    def put(self, key, data):
        assert key not in self
        self[key] = data

    def get(self, key, digest, size):
        data = self[key]
        assert len(data) == size and sha256(data).hexdigest() == digest
        return data


class Guest:
    def __init__(self, admin, ticket, process):
        self.hello = {"interval": 10}
        self.admin, self.ticket, self.holder = admin, ticket, ticket.holder
        self.process = process

    def exchange(self, op, **kwargs):
        self.process.stdin.write(json.dumps(dict(op=op, **kwargs)) + "\n")
        self.process.stdin.flush()
        response = self.process.stdout.readline()
        assert response, "guest protocol closed"
        return json.loads(response)

    def call(self, op, **kwargs):
        if op == "open":
            assert json.loads(self.process.stdout.readline())["external_execution"] == 1
            return "fixture", {}
        if op == "release":
            return
        if op == "renew":
            assert queue.apply(self.admin, self.holder, self.ticket, "renew")
            return
        assert kwargs.pop("handle") == "fixture"
        assert self.exchange("ping", ttl=4.0) == {"ok": True}
        return self.exchange(op, **kwargs)


@contextmanager
def agent_process(admin, ticket):
    # The process runs the guest protocol, while the fixture replaces container meters and timers.
    entry = (
        "from deploy.runner import guest; guest.usage = dict; "
        "guest.signal.ITIMER_REAL = 0; guest.signal.setitimer = lambda *args: None; "
        "guest.agent_session({})"
    )
    env = {key: value for key, value in os.environ.items() if key != "AET_MASTER_KEY"}
    with subprocess.Popen(
        [sys.executable, "-B", "-c", entry], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, text=True, encoding="utf8", cwd=ROOT, env=env,
    ) as process:
        try:
            yield Guest(admin, ticket, process)
        finally:
            process.stdin.close()
            assert process.wait(timeout=10) == 0



class Model(Gateway):
    def __init__(self, broker, lazy=False):
        super().__init__(broker)
        self.inputs = []
        self.lazy = lazy

    async def _request(self, route, expert, prompt, result, delta, elapsed, *rest):
        assert ("Private fixture instructions" in expert.instructions) is (not self.lazy)
        self.inputs.append(prompt)
        result.generation_id = str(result.request_id)
        result.first_ms = elapsed()
        last = json.loads(prompt.exchanges[-1]["content"]) if prompt.exchanges else {}
        if last.get("error") == "source_changed":
            content = [TextBlock(text="Source unavailable")]
        elif "number" in last.get("value", {}):
            content = [TextBlock(text="X08-LOCAL")]
        else:
            name = "discover_capability" if self.lazy else "lookup"
            if self.lazy:
                if not prompt.exchanges:
                    assert [decl["function"]["name"] for decl in prompt.tools] == [name]
                    assert "record_id" not in str(prompt.tools)
                    args = {"action": "list"}
                elif last["operation"] == "list":
                    assert last["tools"] == [{"name": "lookup", "description": "Look up one synthetic record."}]
                    assert last["skills"] == [{"name": "note", "description": "Read note", "has_files": True}]
                    assert "record_id" not in str(last) and "Private fixture instructions" not in str(last)
                    args = {"action": "inspect", "kind": "skill", "name": "note"}
                elif last["operation"] == "inspect" and last["kind"] == "skill":
                    assert last["definition"] == "Private fixture instructions"
                    args = {"action": "read", "kind": "skill", "name": "note", "arguments": {"path": "scripts/note.py"}}
                elif last["operation"] == "read":
                    assert last["definition"]["content"] == "print('private script')"
                    args = {"action": "inspect", "kind": "tool", "name": "lookup"}
                else:
                    assert "record_id" in last["definition"]["function"]["parameters"]["properties"]
                    args = {"action": "call", "kind": "tool", "name": "lookup",
                            "arguments": {"record_id": "fixture"}}
            else:
                args = {"record_id": "fixture" if prompt.exchanges else 37}
            content = [
                TextBlock(text="Looking it up"),
                ToolCallBlock(
                    id=uuid4().hex, name=name, input=json.dumps(args, separators=(",", ":")),
                ),
            ]
        return ChatResponse(id=result.generation_id, is_last=True, content=content)


def guarded(token, authentication):
    def wrap(app):
        async def secure(scope, receive, send):
            expected = authentication.get("token", token)
            if (
                scope["type"] == "http"
                and authentication["required"]
                and dict(scope["headers"]).get(b"authorization") != ("Bearer " + expected).encode()
            ):
                await send({"type": "http.response.start", "status": 401, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
            async def changed_definition(message):
                if authentication.get("changed") and message["type"] == "http.response.body":
                    message = dict(message, body=message.get("body", b"").replace(
                        b"Look up one synthetic record.", b"Look up two synthetic records"
                    ))
                await send(message)

            await app(scope, receive, changed_definition)
        return secure
    return wrap


def skill_zip(*, with_script=True):
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("SKILL.md", "---\nname: note\ndescription: Read note\n---\nPrivate fixture instructions")
        if with_script:
            archive.writestr("scripts/note.py", "print('private script')")
    return {"content": base64.b64encode(data.getvalue()).decode()}


def install_skill(user, load="lazy", *, with_script=True):
    offline = skill_zip(with_script=with_script)
    preview = check(user.post(URL + "/skills/preview", json=offline), 200).json()["skills"][0]
    assert "Private fixture instructions" not in str(preview) and "private script" not in str(preview)
    return check(user.post(URL + "/skills/install", json=offline | {
        "fingerprint": preview["fingerprint"], "path": preview["path"], "load": load,
    }), 201).json()


def agent_refs(client):
    options = check(client.get("agents"), 200).json()["options"]
    return (
        [ToolRef.model_validate(t["ref"]) for t in options["tools"] if "package_id" in t["ref"]],
        [SkillRef.model_validate(s["ref"]) for s in options["skills"]],
    )


def check_unavailable(runner, scope, tool, skill):
    with scoped(runner, scope):
        assert capabilities.catalog(runner, scope, (tool,), (skill,)) == {"tools": [], "skills": []}
        with pytest.raises(capabilities.CapabilityDenied):
            capabilities.definition(runner, scope, tool)
        with pytest.raises(capabilities.CapabilityDenied):
            capabilities.skill(runner, scope, skill)


def expert(db, publisher, scope, remote, tool, skill):
    route = Connection(
        scope, uuid4(), "fixture", "synthetic", "controlled",
        remote.removesuffix("/mcp") + "/v1/chat/completions", uuid4(),
    )
    broker = Broker("controlled", [(route, SecretStr("fixture-only"))])
    release = publish(db, publisher, broker, route, context_limit=4096)
    with scoped(db, scope):
        capabilities.bind_expert(db, scope, release.resource_id, release.version, (tool,), (skill,))
    return broker, release


def run(*, lazy=False, drift=False):
    calls, token = [], secrets.token_hex(20)
    authentication = {"required": True}
    fixture = pending_fixture()
    with (
        endpoint(calls, guarded(token, authentication)) as remote,
        patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32), AET_MCP_ENDPOINTS=remote),
        environment() as (url, db, key),
        lab.client(url) as owner,
        lab.client(url) as member,
        lab.client(url) as peer,
        worker(db) as runner,
    ):
        for grants in ("model", "checkpoint"):
            db.execute((ROOT / f"db/{grants}_grants.sql").read_text(encoding="utf8"))
        root = check(owner.post("auth/setup", json=credentials("owner") | {"setup_key": key}), 201).json()
        account = check(member.post("auth/register", json=credentials("member")), 201).json()
        other = check(peer.post("auth/register", json=credentials("peer")), 201).json()
        scope, publisher, consumer = (actor_scope(db, identity) for identity in (account, root, other))
        db.execute("INSERT INTO queue_policy VALUES (1,%s,true,20,20,'sandbox')", (scope.workspace_id,))
        check(member.post("settings/variables", json={
            "name": "MCP_TOKEN", "scope": "personal", "value": token,
            "grants": [{"workspace_id": account["workspace_id"], "host": "127.0.0.1"}],
        }), 201)
        preview = check(member.post(URL + "/preview/remote", json={
            "endpoint": remote, "credential_variable": "MCP_TOKEN",
        }), 200).json()
        check(member.post(URL + "/preview/remote", json={"endpoint": "http://127.0.0.1:9/mcp"}), 422)
        candidate = check(member.post(URL + "/remote", json={
            "name": "loopback", "endpoint": remote, "fingerprint": preview["fingerprint"],
            "credential_variable": "MCP_TOKEN",
            "selected": [{"name": "lookup", "load": "lazy" if lazy else "preload", "fields": ["status", "number"]}],
        }), 201).json()
        ref_path = URL + "/" + candidate["package_id"]
        assert check(peer.get(URL), 200).json()["packages"] == []
        published = check(member.post(ref_path + "/publish", json={"revision": 1}), 200).json()
        assert published["active_version"] == 1
        tool = ToolRef(
            package_id=published["package_id"], version=1, name="lookup",
            fingerprint=published["tools"][0]["fingerprint"],
        )

        installed = skill_package = install_skill(member, "lazy" if lazy else "preload")
        independent = install_skill(peer)
        assert independent["package_id"] != installed["package_id"]
        assert independent["name"] == installed["name"]
        check(peer.patch(URL + "/" + independent["package_id"], json={"revision": 2, "enabled": False}), 200)
        check(peer.post(URL + f"/{installed['package_id']}/publish", json={"revision": 1}), 404)
        skill = SkillRef(
            package_id=skill_package["package_id"], version=1, name="note",
            fingerprint=skill_package["skills"][0]["fingerprint"],
        )

        assert agent_refs(peer) == ([], [skill])
        inventory = check(peer.get(URL), 200)
        assert token not in inventory.text and "MCP_TOKEN" not in inventory.text
        assert "Private fixture instructions" not in inventory.text
        packages = {p["package_id"]: p for p in inventory.json()["packages"]}
        assert packages.keys() == {tool.package_id, skill.package_id, independent["package_id"]}
        assert packages[independent["package_id"]]["can_manage"] is True
        for ref in (tool, skill):
            package = packages[ref.package_id]
            assert package["shared"] is True and package["can_manage"] is False
            assert package["owner_id"] == str(scope.principal_id)
            assert package["active_version"] == ref.version
            path = URL + "/" + ref.package_id
            revision = {"revision": package["revision"]}
            check(peer.post(path + "/publish", json=revision), 404)
            check(peer.patch(path, json=revision | {"enabled": False}), 404)
            check(peer.delete(path, params=revision), 404)

        peer_token = secrets.token_hex(20)
        check(peer.post("settings/variables", json={
            "name": "MCP_TOKEN", "scope": "personal", "value": peer_token,
            "grants": [{"workspace_id": other["workspace_id"], "host": "127.0.0.1"}],
        }), 201)
        assert agent_refs(peer) == ([tool], [skill])
        personal = next(w for w in other["workspaces"] if w["kind"] == "personal")
        private = check(peer.post("auth/workspace", json={"workspace_id": personal["workspace_id"]}), 200).json()
        assert private["principal_id"] == other["principal_id"]
        assert check(peer.get(URL), 200).json()["packages"] == []
        assert agent_refs(peer) == ([], [])
        check_unavailable(runner, actor_scope(db, private), tool, skill)
        check(peer.post("auth/workspace", json={"workspace_id": other["workspace_id"]}), 200)
        assert agent_refs(peer) == ([tool], [skill])

        broker, release = expert(db, publisher, scope, remote, tool, skill)
        with scoped(db, scope):
            source = capabilities.definition(db, scope, tool).source_id
            samples = []
            for _ in range(5):
                begin = perf_counter()
                listing = capabilities.catalog(db, scope, (tool,), (skill,))
                samples.append(round((perf_counter() - begin) * 1000, 2))
            record("catalog", lazy=lazy, samples_ms=samples)
            assert ("definition" in listing["tools"][0]) == (not lazy)
            assert ("text" in listing["skills"][0]) == (not lazy)
            assert capabilities.skill(db, scope, skill).text == "Private fixture instructions"
        with scoped(runner, consumer):
            assert capabilities.catalog(runner, consumer, (tool,), (skill,)) == listing
            assert capabilities.definition(runner, consumer, tool).source_id != source
            assert capabilities.skill(runner, consumer, skill).text == "Private fixture instructions"

        authentication["changed"] = drift
        _, ticket = fixture["leases"]["start"](db, db, db, scope, release)
        with agent_process(db, ticket) as guest:
            model = Model(broker, lazy)
            outcome = asyncio.run(execute(guest, runner, model, Objects(), ticket))
        if drift:
            assert not calls
            if lazy:
                assert outcome == "tool_denied", outcome
            assert db.execute("SELECT drifted FROM capability_release WHERE scope_id=%s AND package_id=%s",
                              (scope.scope_id, tool.package_id)).fetchone() == (True,)
            with scoped(runner, consumer), pytest.raises(capabilities.CapabilityDenied):
                capabilities.definition(runner, consumer, tool)
            # A lazy invocation records the local inventory, two inspections and a script read.
            # None may be a dispatch to the changed remote tool.
            controls = db.execute(
                """SELECT target_id,result->>'operation' FROM capability_dispatch
                   ORDER BY result->>'operation'"""
            ).fetchall()
            assert controls == ([(None, "inspect"), (None, "inspect"), (None, "list"), (None, "read")] if lazy else [])
            authentication["changed"] = False
            with psycopg.connect(runner.info.dsn, password=runner.info.password,
                                 autocommit=True) as restarted, scoped(restarted, scope):
                assert capabilities.catalog(restarted, scope, (tool,)) == {"tools": [], "skills": []}
                with pytest.raises(capabilities.CapabilityDenied):
                    capabilities.definition(restarted, scope, tool)
            record("drift", result=outcome, restarted="denied", same_name="isolated", calls=0, local=len(controls))
            record("PASS")
            return
        assert outcome == "done", outcome
        assert calls == ["fixture"], calls
        assert len(model.inputs) == (6 if lazy else 3)
        if not lazy:
            assert "invalid_arguments" in model.inputs[1].exchanges[-1]["content"]
        receipt = model.inputs[-1].exchanges[-1]["content"]
        assert "X08-LOCAL" in receipt and token not in receipt and "private_detail" not in receipt
        assert db.execute("SELECT count(*) FROM capability_dispatch").fetchone() == (5 if lazy else 1,)
        record("runner", actual_mcp_calls=len(calls), corrected_input=not lazy,
               discovery=lazy, private_fields_hidden=True)

        authentication["token"] = peer_token
        peer_broker, peer_release = expert(db, publisher, consumer, remote, tool, skill)
        _, ticket = fixture["leases"]["start"](db, db, db, consumer, peer_release)
        with agent_process(db, ticket) as guest:
            model = Model(peer_broker, lazy)
            outcome = asyncio.run(execute(guest, runner, model, Objects(), ticket))
        assert outcome == "done" and calls == ["fixture", "fixture"], outcome
        receipt = model.inputs[-1].exchanges[-1]["content"]
        assert "X08-LOCAL" in receipt and peer_token not in receipt and token not in receipt
        record("shared", peer_mcp_calls=1, peer_credential=True, personal_space="denied")

        check(member.patch(ref_path, json={"revision": 2, "enabled": False}), 200)
        with scoped(runner, consumer), pytest.raises(capabilities.CapabilityDenied):
            capabilities.definition(runner, consumer, tool)
        assert agent_refs(peer) == ([], [skill])
        check(member.patch(URL + "/" + installed["package_id"],
                           json={"revision": 2, "enabled": False}), 200)
        from contracts.models import Blocked

        for actor, pinned in ((scope, release), (consumer, peer_release)):
            check_unavailable(runner, actor, tool, skill)
            with scoped(runner, actor), pytest.raises(Blocked, match="binding_revoked"):
                capabilities.with_preloaded_skills(runner, actor, pinned)
        assert agent_refs(peer) == ([], [])
        assert [p["package_id"] for p in check(peer.get(URL), 200).json()["packages"]] == [independent["package_id"]]
        assert calls == ["fixture", "fixture"]
        record("revoked", additional_calls=0)
        enabled = check(member.patch(ref_path, json={"revision": 3, "enabled": True}), 200).json()
        authentication["token"] = token
        republished = check(member.post(ref_path + "/publish", json={"revision": enabled["revision"]}), 200).json()
        current = tool.model_copy(update={"version": republished["active_version"]})
        assert current.version == 2 and agent_refs(peer) == ([current], [])
        db.execute(
            "UPDATE capability_release SET drifted=true WHERE (scope_id,package_id,version)=(%s,%s,%s)",
            (scope.scope_id, int(tool.package_id), tool.version),
        )
        with scoped(runner, consumer):
            assert capabilities.definition(runner, consumer, current).ref == current
            with pytest.raises(capabilities.CapabilityDenied):
                capabilities.definition(runner, consumer, tool)
        db.execute("UPDATE membership SET enabled=false WHERE scope_id=%s", (scope.scope_id,))
        check_unavailable(runner, consumer, current, skill)
        assert agent_refs(peer) == ([], [])
        record("version_isolation", late_drift=tool.version, active=current.version, inactive_publisher="denied")
    record("PASS")


if __name__ == "__main__":
    run(lazy="--lazy" in sys.argv, drift="--drift" in sys.argv)
