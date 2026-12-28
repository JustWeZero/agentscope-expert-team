"""Install the independently observed synthetic stock tool as an ordinary personal package."""

import asyncio
import base64
import json
from io import BytesIO
from zipfile import ZipFile

from app.gateway.mcp.transport import session, tools


async def inspect_tool(url, token, name):
    async with session(url, token) as client:
        return (await tools(client))[name].model_dump()


def install_tool(user, url, name, label, *, token=None, fields=("quantity", "ref")):
    tool = asyncio.run(inspect_tool(url, token, name))
    manifest = dict(name=label, endpoint=url, tools=[dict(spec=tool, fields=list(fields))])
    if token:
        manifest["credential_variable"] = "WAREHOUSE_TOKEN"
        workspace = user.get("auth/me").raise_for_status().json()["workspace_id"]
        response = user.post("settings/variables", json={
            "scope": "personal", "name": "WAREHOUSE_TOKEN", "value": token,
            "grants": [{"workspace_id": workspace, "host": "127.0.0.1"}],
        })
        assert response.status_code == 201
    data = BytesIO()
    with ZipFile(data, "w") as bundle:
        bundle.writestr("manifest.json", json.dumps(manifest))
    path = "settings/capabilities"
    package = {"content": base64.b64encode(data.getvalue()).decode()}
    preview = user.post(path + "/preview/bundle", json=package).raise_for_status().json()
    package["fingerprint"] = preview["fingerprint"]
    created = user.post(path + "/bundle", json=package).raise_for_status().json()
    user.post(path + "/" + created["package_id"] + "/publish", json={"revision": 1}).raise_for_status()
    choices = user.get("agents").raise_for_status().json()["options"]["connections"]
    return next(item["ref"] for item in choices if item["label"] == f"{label} · {name}")


def install_package(user, peer):
    return install_tool(user, peer.url, "stock_agent", "个人乙仓", token=peer.token)
