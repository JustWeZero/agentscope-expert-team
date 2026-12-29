"""Provision an explicitly selected organization preset through the local API."""

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import httpx

from contracts.agents import AgentContent

INVITATION = Path("/tmp/aet-member.invite")
INSTRUCTIONS = "按用户的问题作答。"


def check(condition, reason):
    if not condition:
        raise SystemExit(reason)


def request(client, path, data=None, *, method=None, headers=None):
    response = client.request(
        method or ("GET" if data is None else "POST"), path, json=data, headers=headers
    )
    if not response.is_success:
        code = response.json()["error"]["code"]
        raise SystemExit(
            f"{path} HTTP {response.status_code} {code} request_id={response.headers.get('x-request-id')}"
        )
    return response


def authenticate(client, owner, action):
    state = request(client, "system/info").json()["setup_state"]
    if state == "required":
        check(action == "install", "请先完成安装。")
        key = Path("/run/secrets/setup_key").read_text().strip()
        identity = request(client, "auth/setup", dict(owner, setup_key=key)).json()
    else:
        identity = request(client, "auth/login", owner).json()
    check(identity["role"] in ("admin", "owner"), "请使用组织管理员账号。")
    spaces = {s["kind"]: s["workspace_id"] for s in identity["workspaces"]}
    request(client, "auth/workspace", {"workspace_id": spaces["personal"]})
    return spaces["public"]


def model_release(client, settings):
    model = request(client, "models", settings).json()
    path = "models/" + model["id"]
    version = {"version": model["version"]}
    verified = request(client, path + "/verify", version).json()
    check(
        verified["status"] == "verified",
        "专用模型验证失败。请模型管理员检查凭据、证书和工具能力。",
    )
    request(client, path + "/publish", version)
    return dict(origin="personal", id=model["id"], **version)


def provision(client, config, action, public):
    name, settings = config["expert"], config["model"]
    body = {"kind": "native", "name": name, "instructions": INSTRUCTIONS}
    key = "onboarding-" + sha256(name.encode()).hexdigest()
    if action == "install":
        aid = request(client, "agents", body, headers={"Idempotency-Key": key}).json()[
            "id"
        ]
    else:
        items = request(client, "agents").json()["items"]
        matches = [
            i["id"]
            for i in items
            if i["name"] == name
            and i["status"] == "draft"
            and i["origin"] == "personal"
        ]
        check(len(matches) == 1, "请核对安装管理员的预置专家名称。")
        aid = matches[0]
    path = f"agents/{aid}"
    draft = request(client, path + "/draft")
    content = draft.json()["content"]
    ref = content["model"]
    expected = AgentContent(name=name, instructions=INSTRUCTIONS, model=ref)
    check(
        draft.json()["kind"] == "native"
        and AgentContent.model_validate(content) == expected,
        "草稿已变更。请组织管理员核对并手动发布。",
    )
    releases = request(client, path + "/releases").json()["releases"]
    latest = releases[0] if releases else None
    if latest:
        check(
            latest["name"] == "安装预置" and latest["status"] == "published",
            "专家已另行发布或停用。请组织管理员检查来源。",
        )
    disabled = False
    if ref:
        check(ref["origin"] == "personal", "请核对安装专用模型的归属。")
        current = request(client, "models/" + ref["id"]).json()
        check(
            all(
                current[k] == value
                for k, value in settings.items()
                if k != "credential"
            )
            and current["version"] == ref["version"],
            "模型参数与原绑定不符。",
        )
        disabled = current["status"] == "disabled"
    if action == "disable-model":
        check(
            latest and latest["content"]["model"] == ref and ref, "没有对应的安装预置。"
        )
        if not disabled:
            request(
                client, "models/" + ref["id"] + "/disable", {"version": ref["version"]}
            )
        return {
            "state": "model_disabled",
            "responsible": "模型管理员",
            "model_id": ref["id"],
        }
    if disabled:
        check(action == "restore", "模型已停用。请模型管理员确认新版本后执行 restore。")
    if not ref or disabled:
        check(action in ("install", "restore"), "尚未绑定模型。")
        ref = model_release(client, settings)
        content["model"] = ref
        draft = request(
            client,
            path + "/draft",
            content,
            method="PUT",
            headers={"If-Match": draft.headers["etag"]},
        )
    if not latest or latest["content"]["model"] != ref:
        check(action in ("install", "restore"), "请完成预置发布。")
        request(
            client,
            path + "/releases",
            {"name": "安装预置"},
            headers={"If-Match": draft.headers["etag"]},
        )
        latest = request(client, path + "/releases").json()["releases"][0]
    selection = {
        "source_id": aid,
        "version": latest["version"],
        "workspace_ids": [public],
    }
    grants = [
        g
        for g in request(client, "presets").json()["grants"]
        if all(g[k] == v for k, v in selection.items()) and not g["all_spaces"]
    ]
    if action == "revoke":
        check(grants, "未找到面向公共空间的授权。")
        request(client, "presets/" + grants[0]["grant_id"] + "/revoke", {})
        return {
            "state": "grant_revoked",
            "responsible": "组织管理员",
            "grant_id": grants[0]["grant_id"],
        }
    check(
        action == "restore" or not grants or not grants[0]["revoked"],
        "该版本的公共空间授权已撤回。请组织管理员确认后执行 restore。",
    )
    preview = request(client, "presets/preview", selection).json()
    check(preview["eligible"], "请组织管理员检查预置依赖和模型授权。")
    result = request(
        client, "presets/apply", dict(selection, fingerprint=preview["fingerprint"])
    ).json()
    return dict(
        state="published",
        model_id=ref["id"],
        model_version=ref["version"],
        **selection,
        **result,
    )


def invite(client, email):
    if INVITATION.exists():
        previous = json.loads(INVITATION.read_text())
        check(previous["email"] == email.strip().lower(), "请先取走现有邀请码。")
        check(
            datetime.fromisoformat(previous["expires_at"]) > datetime.now(UTC),
            "请清理已过期的邀请码文件。",
        )
        return previous["invitation_id"]
    invitation = request(
        client, "auth/invitations", {"email": email, "role": "member"}
    ).json()
    with INVITATION.open("x") as file:
        json.dump(invitation, file)
    return invitation["invitation_id"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("install", "disable-model", "revoke", "restore")
    )
    action = parser.parse_args().action
    os.umask(0o077)
    config = json.load(sys.stdin)
    with httpx.Client(
        base_url="http://127.0.0.1:8000/api/v1/",
        timeout=180,
        trust_env=False,
        headers={"X-Requested-With": "aet-web"},
    ) as client:
        public = authenticate(client, config["owner"], action)
        try:
            result = provision(client, config, action, public)
            if action == "install":
                result["invitation_id"] = invite(client, config["invite"])
            print(json.dumps(result, ensure_ascii=False))
        finally:
            request(client, "auth/workspace", {"workspace_id": public})
            request(client, "auth/logout", {})


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - never expose credentials in process diagnostics
        sys.exit(f"引导失败 {type(exc).__name__}。请检查输入、服务状态和管理员权限。")
