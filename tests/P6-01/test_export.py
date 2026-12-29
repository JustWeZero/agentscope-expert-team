import json
import re

import pytest
from fastapi.routing import APIRoute

from app.api import app
from contracts.export.__main__ import contract, export


def routes(router, prefix=""):
    for route in router.routes:
        if isinstance(route, APIRoute) and route.include_in_schema:
            yield from (
                (prefix + route.path_format, method.lower()) for method in route.methods
            )
        elif hasattr(route, "original_router"):
            yield from routes(
                route.original_router, prefix + route.include_context.prefix
            )


def test_export_matches_deployed_operations(tmp_path):
    export(tmp_path, "/aet/")
    spec = json.loads((tmp_path / "openapi.json").read_text("utf-8"))
    assert spec["servers"] == [{"url": "/aet"}]
    assert {(p, m) for p, methods in spec["paths"].items() for m in methods} == set(
        routes(app)
    )
    for path, methods in app.openapi()["paths"].items():
        for method, original in methods.items():
            operation = spec["paths"][path][method]
            assert operation.get("requestBody") == original.get("requestBody")
            assert set(operation["responses"]) == set(original["responses"])
            assert all(
                p in operation["parameters"] for p in original.get("parameters", [])
            )
    for name, schema in app.openapi()["components"]["schemas"].items():
        assert spec["components"]["schemas"][name] == schema
    for link in re.findall(r'"\$ref": "(#[^"]+)"', json.dumps(spec)):
        node = spec
        for part in link[2:].split("/"):
            node = node[part]
    assert (tmp_path / "index.html").is_file()


def test_receipts_validation_and_streams():
    paths = contract("")["paths"]
    submit = paths["/api/v1/tasks"]["post"]
    assert submit["responses"]["200"]["content"]["application/json"]["schema"][
        "$ref"
    ].endswith("/Receipt")
    assert submit["responses"]["422"]["content"]["application/json"]["schema"][
        "$ref"
    ].endswith("/RequestError")
    assert {h["name"] for h in submit["parameters"] if h["required"]} >= {
        "Idempotency-Key",
        "X-Requested-With",
    }
    trial = paths["/api/v1/workspace/agent-connections/{cid}/trial"]["post"]
    assert trial["responses"]["200"]["content"]["application/json"]["schema"][
        "required"
    ] == ["result"]
    assert any(p["name"] == "If-Match" and p["required"] for p in trial["parameters"])
    for path in (
        "/api/v1/tasks/{root_id}/stream",
        "/api/v1/conversations/{conversation_id}/stream",
    ):
        assert "text/event-stream" in paths[path]["get"]["responses"]["200"]["content"]


@pytest.mark.parametrize(
    "prefix", ["https://invalid", "/../../site", "//other", "/?token=x", "/#bad"]
)
def test_prefix_is_a_path(prefix):
    with pytest.raises(ValueError):
        contract(prefix)
