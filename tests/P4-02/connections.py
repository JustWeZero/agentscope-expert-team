import os
from contextlib import contextmanager
from unittest.mock import patch
from uuid import uuid4


@contextmanager
def targets(*peers):
    """Expose loopback test endpoints to this process and to API processes started within it."""
    env = {"AET_MCP_ENDPOINTS": ",".join(peer.url for peer in peers)}
    with patch.dict(os.environ, env):
        yield env


def spec(peer, name="乙仓", mode="query"):
    if mode == "query":
        capability = dict(tool="stock_agent", fields=["date"])
    elif mode in ("submit", "jobs"):
        capability = dict(tool="transfer", fields=["quantity"])
        if mode == "jobs":
            capability.update(query="status", read="read", stop="stop")
    else:
        raise ValueError(mode)
    return dict(name=name, endpoint=peer.url, token=peer.token, timeout=10, capabilities=[capability])


def root(shared=False):
    return ("workspace/" if shared else "") + "agent-connections"


def write(api, path, body=None, *, draft=None, method="POST", status=200, key=None):
    headers = {"Idempotency-Key": key or uuid4().hex}
    if draft:
        headers["If-Match"] = f'"draft:{draft["id"]}:{draft["revision"]}"'
    response = api.request(method, path, json=body or {}, headers=headers)
    if response.status_code != status:
        raise AssertionError((method, path, status, response.status_code, response.text[:240]))
    if body and body.get("token"):
        assert body["token"] not in response.text
    return response.json()


def publish(api, peer, name="乙仓", mode="query", shared=False):
    """Register, detect and publish one MCP capability using a signed-in lab client."""
    base = root(shared)
    draft = write(api, base, spec(peer, name, mode), status=201)
    path = f'{base}/{draft["id"]}'
    draft = write(api, path + "/detect", draft=draft)
    assert draft["verified"], draft["problems"]
    released = write(api, path + "/publish", {"name": name + " 1"}, draft=draft)
    return released["versions"][0]["references"][0]
