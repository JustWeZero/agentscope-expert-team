"""Exercise first installation and publication through the personal package API."""


def install_tool(user, url, name, label, *, token=None, fields=("quantity", "ref")):
    path = "settings/capabilities"
    remote = {"endpoint": url}
    if token:
        workspace = user.get("auth/me").raise_for_status().json()["workspace_id"]
        response = user.post("settings/variables", json={
            "scope": "personal", "name": "WAREHOUSE_TOKEN", "value": token,
            "grants": [{"workspace_id": workspace, "host": "127.0.0.1"}],
        })
        assert response.status_code == 201
        remote["credential_variable"] = "WAREHOUSE_TOKEN"
    preview = user.post(path + "/preview/remote", json=remote).raise_for_status().json()
    package = {**remote, "name": label, "fingerprint": preview["fingerprint"],
               "selected": [{"name": name, "fields": list(fields)}]}
    created = user.post(path + "/remote", json=package).raise_for_status().json()
    user.post(path + "/" + created["package_id"] + "/publish", json={"revision": 1}).raise_for_status()
    choices = user.get("agents").raise_for_status().json()["options"]["connections"]
    return next(item["ref"] for item in choices if item["label"] == f"{label} · {name}")


def install_package(user, peer):
    return install_tool(user, peer.url, "stock_agent", "个人乙仓", token=peer.token)
