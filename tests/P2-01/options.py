"""Member options follow the published version, its host grant and the selected workspace."""

import os
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e/p1/personal"))
from scenario import BASE, emit, fixture, integration, post

from contracts.agents import AgentOptions
from contracts.tools.mcp import SkillRef, ToolRef
from contracts.tools.native import SPECS


def verify(state):
    user = state.user
    offline = integration.bundle()
    preview = post(user, BASE + "/preview/bundle", offline)
    package = post(
        user, BASE + "/bundle", offline | {"fingerprint": preview["fingerprint"]}, 201
    )
    post(user, BASE + "/" + package["package_id"] + "/publish", {"revision": 1})

    def choices():
        response = user.get("agents")
        assert response.status_code == 200, (
            response.status_code,
            response.headers.get("x-request-id"),
        )
        for private in (
            state.model.secret,
            state.model.base,
            "Private fixture instructions",
            "MCP_TOKEN",
            "check_preset_edit",
        ):
            assert private not in response.text
        return AgentOptions.model_validate(response.json()["options"])

    result = choices()
    assert [m.ref.origin for m in result.models] == ["personal"]
    assert len(result.tools) == len(SPECS) + 1
    (connection,) = result.connections
    assert connection.ref.origin == "personal" and connection.ref.version
    external = post(
        user,
        "agents",
        dict(kind="external", name="查询员", connection=connection.ref.model_dump()),
        201,
        headers={"Idempotency-Key": uuid4().hex},
    )
    external_path = "agents/" + external["id"] + "/draft"
    assert (
        user.get(external_path).json()["permissions"]["external_targets"]
        == connection.external_targets
    )
    (remote,) = [t for t in result.tools if isinstance(t.ref, ToolRef)]
    assert len(result.skills) == 1 and isinstance(result.skills[0].ref, SkillRef)
    (writer,) = [item for item in result.tools if item.ref.name == "file_edit"]
    body = dict(
        kind="native",
        name="资料核验",
        model=result.models[0].ref.model_dump(),
        tools=[writer.ref.model_dump(), remote.ref.model_dump()],
        skills=[result.skills[0].ref.model_dump()],
    )
    made = post(user, "agents", body, 201, headers={"Idempotency-Key": uuid4().hex})
    path = "agents/" + made["id"] + "/draft"
    summary = user.get(path).json()["permissions"]
    assert (
        summary["unavailable"] == 0
        and writer.writable_objects == summary["writable_objects"]
    )
    assert remote.external_targets[0] in summary["external_targets"]
    with patch.dict(os.environ, AET_MCP_ENDPOINTS=""):
        assert len(choices().tools) == len(SPECS)
        assert user.get(path).json()["permissions"]["unavailable"] == 1
    assert remote in choices().tools
    name = state.active["package_id"]
    updated = user.patch(BASE + "/" + name, json={"revision": 2, "enabled": False})
    assert updated.status_code == 200
    assert not choices().connections
    assert user.get(external_path).json()["permissions"]["unavailable"] == 1
    assert len(choices().tools) == len(SPECS)
    assert user.get(path).json()["permissions"]["unavailable"] == 1
    emit(
        "options", private_model=True, builtins=len(SPECS), mcp=1, skills=1, disabled=1
    )


if __name__ == "__main__":
    with fixture() as state:
        verify(state)
    emit("PASS")
