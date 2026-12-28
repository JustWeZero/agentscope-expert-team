import json
import os
import secrets
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from connections import publish, root, spec, targets, write

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT), str(HERE.parent / "P1-18"), str(HERE.parent / "e2e/external"),
                str(HERE.parent / "P4-01")]
from cross_revocation import check, credentials, environment, lab, record
from site_fixture import secure_site
from warehouse import warehouse
from app.connectors import catalog
from app.identity import Rejected
from app.storage import Scope, scoped
from contracts.agents import ConnectionRef
import psycopg
import pytest


def get(api, path, status=200):
    return check(api.get(path), status).json()


def calls(peer):
    return [e for e in peer.events() if e["method"] == "tools/call"]


def lifecycle(api, outsider, peer, other, db):
    data = spec(peer)
    draft = write(api, root(), data, status=201, key="create")
    assert write(api, root(), data, status=201, key="create") == draft
    write(api, root(), data | {"token": "different"}, key="create", status=409)
    write(api, root(), data, status=409)
    path = f'{root()}/{draft["id"]}'
    get(outsider, path + "/draft", 404)
    assert not get(outsider, root())["items"]
    write(outsider, path + "/copy", {"name": "copy"}, draft=draft, status=404)
    copy = write(api, path + "/copy", {"name": "副本"}, draft=draft, status=201)
    assert copy["duplicates"] == ["乙仓"] and not copy["draft"]["credential_version"]
    clone = f'{root()}/{copy["id"]}'
    write(api, clone + "/detect", draft=copy, status=409)
    assert write(api, clone, draft=copy, method="DELETE")["deleted"]
    get(api, clone + "/draft", 404)
    record("X33-01", member="ordinary", outsider=404, duplicate=True, copy_has_secret=False,
           deleted_unused=True, conflicting_token=409)

    def command(op, body=None, **kwargs):
        return write(api, f"{path}/{op}", body, draft=draft, **kwargs)

    def save(**kwargs):
        return command("draft", data | {"token": None} | kwargs, method="PUT")

    name = {"name": "首次发布"}
    command("publish", name, status=409)
    original = draft
    for _ in range(3):
        draft = command("detect")
        assert draft["verified"] and draft["report"]["subject"] == peer.subject
    assert len([e for e in peer.events() if e["method"] == "tools/list"]) == 3 and not calls(peer)
    write(api, path + "/draft", data, method="PUT", draft=original, status=412)
    assert get(api, path + "/draft") == draft
    record("X33-02", detections=3, business=0, stale=412, mcp=draft["report"]["protocol_version"])
    trial = dict(tool="stock_agent", arguments={"date": "2026-12-01"})
    command("trial", trial | {"arguments": {"date": "2026-12-01", "extra": "secret"}}, status=422)
    result = command("trial", trial, key="readonly")
    assert result["result"]["quantity"] == 12
    assert result == command("trial", trial, key="readonly") and len(calls(peer)) == 1
    assert calls(peer)[0]["arguments"] == trial["arguments"]
    write(api, path, draft=draft, method="DELETE", status=409)
    draft = command("publish", name)
    first = get(api, path + "/versions/1")
    get(outsider, path + "/versions/1", 404)
    assert first["name"] == name["name"] and first["report"] == draft["report"]
    for change in ("schema", "output", "description", "tools"):
        peer.drift(change)
        command("publish", name, status=409)
        draft = get(api, path + "/draft")
        assert not draft["verified"]
        draft = command("detect")
        diff = draft["changes"]
        if change == "tools":
            assert diff["added"] == ["transfer"]
        else:
            assert diff["changed"]["stock_agent"] == [
                dict(schema="parameters", output="result", description="description")[change]
            ]
        record("X33-02-drift", change=change, old_publication=409, diff=diff, verified=draft["verified"])
        peer.drift("none")
        draft = command("detect")
        if change == "tools":
            assert draft["changes"]["removed"] == ["transfer"]

    for patch_data in (dict(timeout=7), dict(token=peer.token),
                       dict(endpoint=other.url, token=other.token)):
        draft = save(**patch_data)
        assert not draft["verified"]
        command("publish", name, status=409)
        draft = command("detect")
        assert draft["verified"]
    write(api, path + "/draft", data | {"token": None}, method="PUT", draft=draft, status=422)
    draft = save(token=peer.token, capabilities=[dict(tool="stock_agent", fields=["date", "system"])])
    draft = command("detect")
    assert not draft["verified"]
    command("publish", name, status=409)
    record("X33-03", timeout=409, credential=409, endpoint=409, missing_rebind=422, extra_field=409)
    draft = save(timeout=8)
    draft = command("detect")
    draft = command("publish", {"name": "二版"})
    assert draft["versions"][0]["version"] == 2
    assert get(api, path + "/versions/2")["draft"]["timeout"] == 8
    draft = command("versions/1/restore")
    assert draft["draft"]["timeout"] == 10 and not draft["verified"]
    assert first == get(api, path + "/versions/1")
    assert len(calls(peer)) == 1 and not calls(other)
    scope = Scope(*db.execute(
        "SELECT scope_id,org_id,workspace_id,principal_id FROM membership WHERE scope_id="
        "(SELECT scope_id FROM mcp_connection WHERE id=%s)", (int(draft["id"]),)
    ).fetchone())
    ref = ConnectionRef.model_validate(first["references"][0])
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as auth, scoped(auth, scope):
        assert [o.ref.version for o in catalog.options(auth, scope)] == [2, 1]
        actual, report = catalog.resolve(auth, scope, ref)
        assert actual["timeout"] == 10 and report == first["report"]
        with pytest.raises(Rejected):
            catalog.resolve(auth, scope, ref.model_copy(update={"fingerprint": "0"*64}))
    draft = command("versions/1/disable")
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as auth, scoped(auth, scope):
        assert [o.ref.version for o in catalog.options(auth, scope)] == [2]
        with pytest.raises(Rejected):
            catalog.resolve(auth, scope, ref)
    chat, = db.execute(
        "INSERT INTO conversation(scope_id) VALUES(%s) RETURNING conversation_id", (scope.scope_id,)
    ).fetchone()
    check(api.delete(f"conversations/{chat}"), 204)
    get(api, f"conversations/{chat}", 404)
    assert get(api, path + "/versions/2")["references"][0]["version"] == 2
    assert draft["versions"][1]["disabled"] and not draft["versions"][0]["disabled"]
    write(api, path, draft=draft, method="DELETE", status=409)
    for table in ("mcp_connection", "mcp_publication", "mcp_receipt", "management_event"):
        assert peer.token not in str(db.execute("SELECT * FROM " + table).fetchall())
    record("X33-04-05", trial=trial, quantity=12, attempts=2, business=len(calls(peer)),
           published=[1, 2], restored_timeout=10, immutable=True, deletion_with_history=409, empty_chat_deleted=204)


def certificate(api):
    with TemporaryDirectory() as tmp, secure_site(tmp) as site, patch.dict(
        os.environ, AET_MCP_TARGETS=json.dumps([site.policy])
    ):
        data = dict(name="证书重绑", endpoint=site.url, token=site.tokens[0],
                    capabilities=[dict(tool="lookup", fields=[])])
        draft = write(api, root(), data, status=201)
        path = f'{root()}/{draft["id"]}'
        draft = write(api, path + "/detect", draft=draft)
        assert draft["verified"]
        changed = site.policy | dict(certificate_sha256="0" * 64)
        with patch.dict(os.environ, AET_MCP_TARGETS=json.dumps([changed])):
            assert not get(api, path + "/draft")["verified"]
            write(api, path + "/publish", {"name": "证书"}, draft=draft, status=403)
            write(api, path + "/detect", draft=draft, status=403)
        assert "tools/call" not in site.events
        record("X33-03-certificate", changed_pin=403, methods=site.events)


def run():
    assert __debug__
    with (
        warehouse() as peer, warehouse() as other, warehouse("jobs") as jobs, warehouse("submit") as submit,
        targets(peer, other, jobs, submit),
        patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32)),
        environment() as (url, db, key),
        lab.client(url) as owner, lab.client(url) as member,
    ):
        check(owner.post("auth/setup", json=credentials("owner") | {"setup_key": key}), 201)
        check(member.post("auth/register", json=credentials("member")), 201)
        lifecycle(member, owner, peer, other, db)
        certificate(member)
        for mode, endpoint in (("jobs", jobs), ("submit", submit)):
            ref = publish(member, endpoint, name=mode, mode=mode)
            path = f'{root()}/{ref["id"]}'
            draft = get(member, path + "/draft")
            write(member, path + "/trial", dict(tool="transfer", arguments={"quantity": 1}),
                  draft=draft, status=403)
            assert ref["tool"] == "transfer" and not calls(endpoint)
            record("X33-write", mode=mode, trial=403, business=0)
        record("PASS", postgres=db.info.server_version)


if __name__ == "__main__":
    run()
