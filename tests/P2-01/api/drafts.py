"""Verify the registered agent API with real sessions and isolated PostgreSQL."""

import json
import os
import runpy
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from starlette.testclient import TestClient

from app import api
from app.storage.migrate import migrate
from contracts.agents import AgentItem, AgentOptions, NativeRef, Option, ResourceRef
from contracts.tools.mcp import SkillRef, ToolRef

ROOT = Path(__file__).resolve().parents[3]
BASE = "/api/v1"
AGENTS = f"{BASE}/agents"
MODEL = ResourceRef(origin="shared", id="1000000", version=1)
PRESET = ResourceRef(origin="preset", id="1000001", version=1)
TOOL = ToolRef(package_id="1000002", version=1, name="lookup", fingerprint="1" * 64)
SKILL = SkillRef(package_id="1000003", version=1, name="format", fingerprint="2" * 64)


def emit(case, **details):
    print(json.dumps(dict(case=case, **details)), flush=True)


def credentials(label):
    return {"email": f"{label}@example.test", "password": uuid4().hex + "A1"}


def client():
    return TestClient(
        api.app,
        base_url="http://127.0.0.1",
        headers={"X-Requested-With": "aet-web"},
    )


def expect(response, status, code=None):
    assert response.status_code == status, (response.status_code, response.text)
    if code:
        assert response.json()["error"]["code"] == code, response.text
    return response.json()


def post(browser, body, key=None):
    return browser.post(
        AGENTS, json=body, headers={"Idempotency-Key": key or uuid4().hex}
    )


def create(browser, body, key=None):
    response = post(browser, body, key)
    result = expect(response, 201)
    assert response.headers["Location"] == f"{AGENTS}/{result['id']}/draft"
    assert set(result) == {"id"}
    return result["id"]


def path(agent):
    return f"{AGENTS}/{agent}/draft"


def contents(browser, agent):
    response = browser.get(path(agent))
    body = expect(response, 200)
    etag = response.headers["ETag"]
    assert etag.startswith('"') and etag.endswith('"')
    assert body["id"] == agent
    return body, etag


def put(browser, agent, content, etag):
    return browser.put(path(agent), json=content, headers={"If-Match": etag})


def login_role(owner, dsn, service):
    name = f"aet_{service}"
    password = uuid4().hex
    owner.execute(
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOBYPASSRLS").format(
            sql.Identifier(name), sql.Literal(password)
        )
    )
    grant = "task_grants.sql" if service == "tasks" else "identity_grants.sql"
    owner.execute((ROOT / "db" / grant).read_text(encoding="utf8"))
    return make_conninfo(dsn, user=name, password=password)


class DependencyFixture:
    """Inject only the authorization projection, keeping API, sessions and storage real."""

    model_active = True

    def __init__(self):
        self.owner_id = None

    def options(self, db, user):
        if user.scope.workspace_id != 1:
            return AgentOptions()
        owns_capabilities = str(user.scope.principal_id) == self.owner_id
        return AgentOptions(
            models=[
                Option(
                    ref=MODEL,
                    label="Test model",
                    modalities=["text"],
                    external_targets=["model.example.test"],
                )
            ]
            if self.model_active
            else [],
            tools=[
                Option(ref=NativeRef(name="calculate"), label="Calculator"),
                *(
                    [Option(ref=TOOL, label="Lookup", recipients=["operator"])]
                    if owns_capabilities
                    else []
                ),
            ],
            skills=[Option(ref=SKILL, label="Formatter")] if owns_capabilities else [],
            candidates=[
                Option(
                    ref=PRESET,
                    label="Preset native",
                    kind="native",
                    modalities=["file"],
                )
            ],
        )

    def published(self, db, user):
        if user.scope.workspace_id != 1:
            return []
        return [
            AgentItem(
                id=PRESET.id,
                name="Preset native",
                kind="native",
                origin="preset",
                status="published",
                can_edit=False,
                version=1,
            )
        ]


def parallel(left, right):
    start = Barrier(2, timeout=8)

    def invoke(action):
        start.wait()
        return action()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(invoke, left)
        second = pool.submit(invoke, right)
        return first.result(timeout=12), second.result(timeout=12)


def save_and_replay(first, other_session, owner):
    key = uuid4().hex
    initial = {"name": "Twin", "kind": "native"}
    count = owner.execute("SELECT count(*) FROM agent_draft").fetchone()[0]
    created = parallel(
        lambda: post(first, initial, key), lambda: post(other_session, initial, key)
    )
    a, b = [expect(reply, 201)["id"] for reply in created]
    assert a == b and owner.execute("SELECT count(*) FROM agent_draft").fetchone() == (
        count + 1,
    )
    expect(post(first, {**initial, "name": "Other"}, key), 409, "idempotency_conflict")

    draft, tag = contents(first, a)
    invalid = ["*", f"W/{tag}", f'{tag}, "other"']
    expect(first.put(path(a), json=draft["content"]), 428, "if_match_required")
    for header in invalid:
        expect(put(first, a, draft["content"], header), 412, "draft_changed")
    expect(
        first.put(
            path(a),
            json=draft["content"],
            headers={"If-Match": tag, "Origin": "https://other.example.test"},
        ),
        403,
        "unsafe_request",
    )
    expect(
        first.put(
            path(a),
            json=draft["content"],
            headers={"If-Match": tag, "X-Requested-With": ""},
        ),
        403,
        "unsafe_request",
    )
    assert contents(first, a) == (draft, tag)

    left = {**draft["content"], "instructions": "Left edit"}
    right = {**draft["content"], "instructions": "Right edit"}
    results = parallel(
        lambda: put(first, a, left, tag), lambda: put(other_session, a, right, tag)
    )
    assert sorted(reply.status_code for reply in results) == [200, 412]
    latest, new_tag = contents(first, a)
    assert latest["revision"] == 2 and new_tag != tag
    winner = next(reply for reply in results if reply.status_code == 200)
    assert latest == winner.json() and new_tag == winner.headers["ETag"]
    loser = next(reply for reply in results if reply.status_code == 412)
    expect(loser, 412, "draft_changed")
    assert create(first, initial, key) == a and contents(first, a) == (latest, new_tag)
    revisions = owner.execute(
        "SELECT revision,content->>'instructions' FROM agent_draft_revision WHERE agent_id=%s ORDER BY revision",
        (int(a),),
    ).fetchall()
    assert revisions == [(1, ""), (2, latest["content"]["instructions"])]
    emit(
        "conditional_write",
        idempotent_concurrent_creates=1,
        winner_status=200,
        loser_status=412,
        strong_etag=True,
        csrf_rejected=True,
        retained_revisions=len(revisions),
    )
    return a


def privacy(first, second, admin, first_account, first_native):
    twins = [
        create(second, {"name": "Twin", "kind": kind})
        for kind in ("native", "external", "supervisor")
    ]
    assert first_native not in twins
    first_items = expect(first.get(AGENTS), 200)["items"]
    second_items = expect(second.get(AGENTS), 200)["items"]
    assert first_native in {item["id"] for item in first_items}
    assert {item["kind"] for item in second_items if item["origin"] == "personal"} == {
        "native",
        "external",
        "supervisor",
    }
    assert not set(twins).intersection(item["id"] for item in first_items)
    for browser in (second, admin):
        expect(browser.get(path(first_native)), 404, "not_found")
        expect(
            put(browser, first_native, {"name": "Overwrite"}, '"guessed"'),
            404,
            "not_found",
        )
    expect(first.get(path(PRESET.id)), 404, "not_found")
    copy = first.post(f"{AGENTS}/{twins[0]}/copy", json={})
    assert copy.status_code in (404, 405)
    expect(
        second.post(
            f"{BASE}/tasks",
            json={
                "command": "submit",
                "resource_id": first_native,
                "version": 1,
                "message": "Try opening a foreign draft",
            },
            headers={"Idempotency-Key": uuid4().hex},
        ),
        404,
        "not_found",
    )

    personal_id = next(
        w["workspace_id"]
        for w in first_account["workspaces"]
        if w["kind"] == "personal"
    )
    expect(
        first.post(f"{BASE}/auth/workspace", json={"workspace_id": personal_id}), 200
    )
    expect(first.get(AGENTS, headers={"X-Workspace-Id": "1"}), 403, "forbidden")
    assert expect(first.get(AGENTS), 200)["items"] == []
    expect(first.get(path(first_native)), 404, "not_found")
    private = create(first, {"name": "Twin", "kind": "external"})
    assert contents(first, private)[0]["kind"] == "external"
    expect(first.post(f"{BASE}/auth/workspace", json={"workspace_id": "1"}), 200)
    expect(first.get(path(private)), 404, "not_found")
    expect(
        first.get(AGENTS, headers={"Authorization": "Bearer no-session"}),
        403,
        "session_required",
    )
    emit(
        "draft_privacy",
        member_types=["native", "external", "supervisor"],
        same_name_isolated=True,
        owner_denied=True,
        other_scope_denied=True,
        read_only_preset=True,
        bearer_denied=True,
    )
    return twins


def references(first, fixtures, own_native, foreign):
    own_external = create(
        first,
        {"name": "Twin", "kind": "external", "instructions": "Describe remote work."},
    )
    supervisor_id = create(
        first, {"name": "Lead", "kind": "supervisor", "is_default": True}
    )
    native, native_tag = contents(first, own_native)
    expect(
        put(
            first,
            own_native,
            dict(
                native["content"],
                model=MODEL.model_dump(),
                tools=[{"name": "calculate"}],
            ),
            native_tag,
        ),
        200,
    )
    source, etag = contents(first, supervisor_id)
    views = expect(first.get(AGENTS), 200)
    assert any(
        item["origin"] == "preset" and not item["can_edit"] for item in views["items"]
    )
    candidates = {
        item["ref"]["id"]: item["kind"] for item in views["options"]["candidates"]
    }
    assert candidates == {
        own_native: "native",
        own_external: "external",
        PRESET.id: "native",
    }
    native_choice = next(
        item
        for item in views["options"]["candidates"]
        if item["ref"]["id"] == own_native
    )
    assert native_choice["capabilities"] == ["Test model", "Calculator"]
    assert native_choice["modalities"] == ["text"] and native_choice[
        "external_targets"
    ] == ["model.example.test"]
    content = dict(
        source["content"],
        model=MODEL.model_dump(),
        tools=[{"name": "calculate"}, TOOL.model_dump()],
        skills=[SKILL.model_dump()],
        candidates=[
            {"id": own_native, "origin": "personal", "version": None},
            PRESET.model_dump(),
        ],
    )
    for invalid in (*foreign, supervisor_id):
        invalid_candidate = {"id": invalid, "origin": "personal", "version": None}
        expect(
            put(
                first,
                supervisor_id,
                dict(content, candidates=[invalid_candidate]),
                etag,
            ),
            409,
            "reference_unavailable",
        )
    expect(
        post(
            first,
            {"name": "Invalid", "kind": "external", "tools": [{"name": "calculate"}]},
        ),
        422,
        "invalid_input",
    )
    expect(
        post(
            first,
            {
                "name": "Invalid",
                "kind": "native",
                "tools": [{"name": "check_preset_edit"}],
            },
        ),
        422,
        "invalid_input",
    )
    edited = expect(put(first, supervisor_id, content, etag), 200)
    assert edited["permissions"] == {
        "modalities": ["text", "file"],
        "writable_objects": [],
        "recipients": ["operator", "Twin"],
        "external_targets": ["model.example.test"],
        "unavailable": 0,
    }

    fixtures.model_active = False
    revised, current = contents(first, supervisor_id)
    assert revised["content"] == edited["content"]
    assert (
        revised["permissions"]["external_targets"] == []
        and revised["permissions"]["unavailable"] == 1
    )
    choices = expect(first.get(AGENTS), 200)["options"]["candidates"]
    native_choice = next(item for item in choices if item["ref"]["id"] == own_native)
    assert (
        native_choice["capabilities"] == ["Calculator"]
        and native_choice["external_targets"] == []
    )
    replaced = expect(
        put(first, supervisor_id, dict(content, responsibilities="Updated"), current),
        200,
    )
    assert replaced["permissions"]["unavailable"] == 1
    expect(
        post(
            first, {"name": "Forbidden", "kind": "native", "model": MODEL.model_dump()}
        ),
        409,
        "reference_unavailable",
    )

    before, prior_tag = contents(first, supervisor_id)
    replacement = create(
        first, {"name": "New lead", "kind": "supervisor", "is_default": True}
    )
    previous, fresh_tag = contents(first, supervisor_id)
    assert (
        not previous["content"]["is_default"]
        and previous["revision"] == before["revision"] + 1
    )
    assert (
        fresh_tag != prior_tag
        and contents(first, replacement)[0]["content"]["is_default"]
    )
    expect(
        put(first, supervisor_id, before["content"], prior_tag), 412, "draft_changed"
    )
    emit(
        "references",
        unauthorized_references_rejected=True,
        revoked_projection_recomputed=True,
        candidate_capabilities_recomputed=True,
        existing_reference_retained=True,
        default_supervisor_unique=True,
    )


def real_options(owner, first, second, principal_id):
    scope_id = owner.execute(
        "SELECT scope_id FROM membership WHERE workspace_id=1 AND principal_id=%s",
        (principal_id,),
    ).fetchone()[0]
    agent_id, model_id = [
        row[0]
        for row in owner.execute(
            "INSERT INTO resource(scope_id,kind,name) VALUES (%s,'agent','Deployed preset'),(%s,'model','Deployed model') RETURNING resource_id",
            (scope_id, scope_id),
        )
    ]
    owner.execute(
        """INSERT INTO resource_version(scope_id,resource_id,version,content_hash,binding_ref)
           SELECT scope_id,resource_id,1,sha256('fixture'),gen_random_uuid() FROM resource
           WHERE scope_id=%s AND resource_id=ANY(%s)""",
        (scope_id, [agent_id, model_id]),
    )
    owner.execute(
        """INSERT INTO model_binding(scope_id,resource_id,version,binding_ref,model_id,model_version,mode,context_limit)
           SELECT scope_id,resource_id,version,binding_ref,%s,1,'deterministic',2048
           FROM resource_version WHERE scope_id=%s AND resource_id=%s""",
        (model_id, scope_id, agent_id),
    )
    visible = expect(first.get(AGENTS), 200)
    assert any(
        row["origin"] == "preset" and row["id"] == str(agent_id) and not row["can_edit"]
        for row in visible["items"]
    )
    assert not expect(second.get(AGENTS), 200)["items"]
    builtin = {choice["ref"]["name"] for choice in visible["options"]["tools"]}
    assert "calculate" in builtin and "check_preset_edit" not in builtin
    model = next(
        choice["ref"]
        for choice in visible["options"]["models"]
        if choice["ref"]["id"] == str(model_id)
    )
    draft = create(
        first,
        {
            "kind": "supervisor",
            "name": "Real catalog draft",
            "model": model,
            "tools": [{"name": "calculate"}],
        },
    )
    assert contents(first, draft)[0]["permissions"]["unavailable"] == 0
    expect(
        post(second, {"kind": "native", "name": "Inaccessible model", "model": model}),
        409,
        "reference_unavailable",
    )
    owner.execute(
        "UPDATE resource_version SET revoked_at=clock_timestamp() WHERE scope_id=%s AND resource_id=%s",
        (scope_id, model_id),
    )
    assert not expect(first.get(AGENTS), 200)["options"]["models"]
    assert contents(first, draft)[0]["permissions"]["unavailable"] == 1
    emit(
        "real_options",
        read_only_preset=True,
        member_model_isolation=True,
        builtin_projection=True,
        disabled_model_removed=True,
    )


def role_boundaries(identity_dsn, scope_a, scope_b, private_agent):
    with psycopg.connect(identity_dsn, autocommit=True) as db:
        assert db.execute("SELECT count(*) FROM agent_draft").fetchone() == (0,)
        with db.transaction():
            db.execute("SELECT set_config('app.scope_id',%s,true)", (str(scope_a),))
            count = db.execute(
                "SELECT count(*) FROM agent_draft_revision WHERE scope_id=%s",
                (scope_b,),
            ).fetchone()[0]
            assert count == 0
            for statement, args, error in (
                (
                    "UPDATE agent_draft_revision SET content='{}' WHERE scope_id=%s",
                    (scope_a,),
                    psycopg.errors.InsufficientPrivilege,
                ),
                (
                    "UPDATE agent_draft SET revision=1 WHERE agent_id=%s",
                    (int(private_agent),),
                    psycopg.errors.CheckViolation,
                ),
            ):
                try:
                    with db.transaction():
                        db.execute(statement, args)
                except error:
                    pass
                else:
                    raise AssertionError("disallowed direct draft write was accepted")
    emit(
        "role_boundaries",
        foreign_history_hidden=True,
        history_update_denied=True,
        revision_rewind_denied=True,
    )


def main():
    assert __debug__
    cluster = runpy.run_path(str(ROOT / "tests/P1-06/cluster.py"))["cluster"]
    with (
        cluster() as dsn,
        psycopg.connect(dsn, autocommit=True) as owner,
        ExitStack() as stack,
    ):
        applied = migrate(owner)
        assert "0034_agent_drafts.sql" in applied and migrate(owner) == []
        identity_dsn = login_role(owner, dsn, "identity")
        tasks_dsn = login_role(owner, dsn, "tasks")
        fixture = DependencyFixture()
        stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": identity_dsn,
                    "TASK_DATABASE_URL": tasks_dsn,
                    "SETUP_KEY": "",
                    "ALLOW_KEYLESS_SETUP": "1",
                    "TASK_ADMISSION_OPEN": "1",
                },
            )
        )
        admin, first, second, other_session, anonymous = [
            stack.enter_context(client()) for _ in range(5)
        ]
        expect(anonymous.get(AGENTS), 401, "unauthenticated")
        expect(admin.post(f"{BASE}/auth/setup", json=credentials("owner")), 201)
        account = credentials("member-a")
        first_identity = expect(first.post(f"{BASE}/auth/register", json=account), 201)
        second_identity = expect(
            second.post(f"{BASE}/auth/register", json=credentials("member-b")), 201
        )
        for identity in (first_identity, second_identity):
            assert identity["role"] == "member" and identity["workspace_id"] == "1"
        expect(other_session.post(f"{BASE}/auth/login", json=account), 200)
        fixture.owner_id = first_identity["principal_id"]
        if "0035_agent_options.sql" in applied:
            real_options(owner, first, second, int(first_identity["principal_id"]))

        with (
            patch.object(api.agents, "load_options", fixture.options),
            patch.object(api.agents, "load_published", fixture.published),
        ):
            first_native = save_and_replay(first, other_session, owner)
            foreign = privacy(first, second, admin, first_identity, first_native)
            references(first, fixture, first_native, foreign)
        scope_a, scope_b = [
            row[0]
            for row in owner.execute(
                "SELECT scope_id FROM membership WHERE workspace_id=1 AND principal_id IN (%s,%s) ORDER BY principal_id",
                (
                    int(first_identity["principal_id"]),
                    int(second_identity["principal_id"]),
                ),
            )
        ]
        role_boundaries(identity_dsn, scope_a, scope_b, first_native)
        emit(
            "environment",
            postgres=owner.execute("SHOW server_version").fetchone()[0],
            migrations=len(applied),
        )
    emit("summary", status="PASS")


if __name__ == "__main__":
    main()
