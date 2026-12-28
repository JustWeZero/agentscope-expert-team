"""Exercise mapping for existing authenticated packages and new remote imports."""

import asyncio
import os

import psycopg

from app import identity
from app.api import COOKIE
from app.gateway.mcp.transport import session, tools
from app.skills.packages import Manifest, Tool
from app.tools import capabilities


async def inspect_tool(url, token, name):
    async with session(url, token) as client:
        return (await tools(client))[name]


def install_tool(user, url, name, label, *, token=None, fields=("quantity", "ref")):
    path = "settings/capabilities"
    if token:
        tool = asyncio.run(inspect_tool(url, token, name))
        workspace = user.get("auth/me").raise_for_status().json()["workspace_id"]
        response = user.post("settings/variables", json={
            "scope": "personal", "name": "WAREHOUSE_TOKEN", "value": token,
            "grants": [{"workspace_id": workspace, "host": "127.0.0.1"}],
        })
        assert response.status_code == 201
        # A legacy authenticated package is already present before the member maps it.
        manifest = Manifest(name=label, endpoint=url, credential_variable="WAREHOUSE_TOKEN",
                            tools=(Tool(spec=tool, fields=fields),))
        with psycopg.connect(os.environ["DATABASE_URL"]) as db:
            scope = identity.authenticate(db, user.cookies[COOKIE]).scope
            db.execute("SELECT set_config('app.scope_id',%s,true)", (str(scope.scope_id),))
            created = capabilities.install(db, scope, manifest)
    else:
        preview = user.post(path + "/preview/remote", json={"endpoint": url}).raise_for_status().json()
        package = {"name": label, "endpoint": url, "fingerprint": preview["fingerprint"],
                   "selected": [{"name": name, "fields": list(fields)}]}
        created = user.post(path + "/remote", json=package).raise_for_status().json()
    user.post(path + "/" + created["package_id"] + "/publish", json={"revision": 1}).raise_for_status()
    choices = user.get("agents").raise_for_status().json()["options"]["connections"]
    return next(item["ref"] for item in choices if item["label"] == f"{label} · {name}")


def install_package(user, peer):
    return install_tool(user, peer.url, "stock_agent", "个人乙仓", token=peer.token)
