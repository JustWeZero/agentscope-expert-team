"""X51-01 local rehearsal. Run against the installation created by site_lab.py only."""

import json
import subprocess
import time
from uuid import uuid4

import httpx
from site_lab import BASE, SITE, compose, run, sql

PROJECT = (SITE / "project").read_text()
assert PROJECT.startswith("aet602-") and (SITE / "peer/ca.pem").is_file()
ACCOUNTS = json.loads((SITE / "accounts").read_text())
CREDENTIAL = (SITE / "peer/credential").read_text()
CONFIG = {
    "owner": ACCOUNTS["owner"],
    "expert": "现场专家",
    "invite": ACCOUNTS["member"]["email"],
    "model": {
        "provider": "internal",
        "model": "team/fixed:7b",
        "credential": CREDENTIAL,
        "protocol": "chat",
        "context_limit": 2048,
        "max_output_tokens": 384,
        "temperature": 0,
    },
}
API = BASE + "api/v1/"
HEADERS = {"X-Requested-With": "aet-web"}


def accepted():
    return run("docker", "logs", PROJECT + "-model").count("accepted")


def command(action, refusal=None):
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-p",
            PROJECT,
            "exec",
            "-T",
            "api",
            "python",
            "-m",
            "ops.onboarding",
            action,
        ],
        check=False,
        cwd=SITE,
        input=json.dumps(CONFIG),
        capture_output=True,
        encoding="utf-8",
    )
    for secret in [
        CREDENTIAL,
        CONFIG["owner"]["password"],
        (SITE / "secrets/setup_key").read_text(),
    ]:
        assert secret not in result.stdout + result.stderr
    if refusal:
        assert result.returncode and refusal in result.stderr
        print("repeat-install denied", flush=True)
        return
    if result.returncode:
        raise RuntimeError(result.stderr[-300:])
    data = json.loads(result.stdout)
    print(
        json.dumps(
            dict(action=action, accepted=accepted(), **data), ensure_ascii=False
        ),
        flush=True,
    )
    return data


def api(client, path, body=None, status=200):
    response = client.request(
        "GET" if body is None else "POST",
        path,
        json=body,
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert CREDENTIAL not in response.text
    assert response.status_code == status, (
        path,
        response.status_code,
        response.headers.get("X-Request-ID"),
    )
    return response.json() if response.content else None


def visible(client, version):
    (preset,) = api(client, "presets")["items"]
    (target,) = api(client, "chat/targets")["items"]
    assert (
        preset["name"] == target["name"] == CONFIG["expert"]
        and target["origin"] == "preset"
    )
    assert preset["version"] == target["version"] == version
    return {"mode": "chat", "resource_id": target["resource_id"], "version": version}


def ask(client, version, prompt="只回答三加四的和。"):
    before = accepted()
    target = visible(client, version)
    preview = api(client, "chat/preview", target)
    receipt = api(
        client,
        "tasks",
        dict(
            target, message=prompt, command="submit", fingerprint=preview["fingerprint"]
        ),
    )
    path = "tasks/" + receipt["root_id"]
    for _ in range(125):
        view = api(client, path)
        if view["state"] not in ("active", "waiting"):
            break
        time.sleep(0.5)
    assert view["state"] == "done" and "7" in view["answer"], (
        view["state"],
        view.get("blocked"),
    )
    assert accepted() == before + 1
    print(
        json.dumps(
            {
                "root": receipt["root_id"],
                "state": view["state"],
                "version": version,
                "generated": 1,
            }
        ),
        flush=True,
    )
    return target, receipt["conversation_id"], view["answer"]


def blocked(client, target):
    before = accepted()
    count = sql("select count(*) from root_task")
    assert (
        not api(client, "presets")["items"] and not api(client, "chat/targets")["items"]
    )
    denied = api(
        client, "tasks", dict(target, message="禁止生成", command="submit"), 409
    )
    assert accepted() == before and sql("select count(*) from root_task") == count
    print(
        json.dumps(
            {"blocked": denied["error"]["code"], "generated": 0, "new_tasks": 0}
        ),
        flush=True,
    )


def exercise():
    assert sql("select count(*) from organization") == "0" and accepted() == 0
    initial = command("install")
    assert initial["created"]
    repeated = command("install")
    assert not repeated["created"] and initial["grant_id"] == repeated["grant_id"]
    assert initial["invitation_id"] == repeated["invitation_id"] and accepted() == 2
    invitation = json.loads(
        compose("exec", "-T", "api", "cat", "/tmp/aet-member.invite")
    )
    assert (
        compose("exec", "-T", "api", "stat", "-c", "%a", "/tmp/aet-member.invite")
        == "600"
    )
    with httpx.Client(
        base_url=API, headers=HEADERS, trust_env=False, timeout=15
    ) as member:
        login = ACCOUNTS["member"]
        setup = dict(
            CONFIG["owner"], setup_key=(SITE / "secrets/setup_key").read_text()
        )
        api(member, "auth/setup", setup, 409)
        registration = dict(login, invite_token=invitation["invite_token"])
        actor = api(member, "auth/register", registration, 201)
        assert (
            api(member, "auth/register", registration, 403)["error"]["code"]
            == "invalid_invite"
        )
        print("repeat-setup=409 repeat-invite=403", flush=True)
        assert actor["role"] == "member" and initial["workspace_ids"] == [
            actor["workspace_id"]
        ]
        assert not api(member, "auth/keys")["keys"]
        assert not api(member, "agents")["options"]["models"]
        assert not api(member, "space-models")["models"]
        ref = {
            "origin": "personal",
            "id": initial["model_id"],
            "version": initial["model_version"],
        }
        api(member, "models/" + ref["id"], status=403)
        api(member, "agents", {"name": "直接绑定", "kind": "native", "model": ref}, 409)
        (personal,) = [w for w in actor["workspaces"] if w["kind"] == "personal"]
        api(member, "auth/workspace", {"workspace_id": personal["workspace_id"]})
        assert (
            not api(member, "presets")["items"] and not api(member, "models")["models"]
        )
        api(member, "models/" + ref["id"], status=404)
        api(member, "agents", {"name": "直接绑定", "kind": "native", "model": ref}, 409)
        api(member, "auth/workspace", {"workspace_id": actor["workspace_id"]})
        print(
            "member-model-list=empty direct-binding=409 personal-scope=404 api-keys=0",
            flush=True,
        )
        target, conversation, answer = ask(member, initial["version"])
        api(member, "auth/logout", {}, 204)
        same = api(member, "auth/login", login)
        assert same["principal_id"] == actor["principal_id"]
        before = accepted()
        assert api(member, "conversations/" + conversation)["answer"] == answer
        assert before == accepted()
        print("relogin=ok reopen=ok generated=0", flush=True)
        assert command("disable-model")["responsible"] == "模型管理员"
        command("install", refusal="模型已停用")
        blocked(member, target)
        restored = command("restore")
        assert (
            restored["version"] > initial["version"]
            and restored["model_id"] != initial["model_id"]
        )
        target, _, _ = ask(member, restored["version"])
        assert command("revoke")["responsible"] == "组织管理员"
        command("install", refusal="授权已撤回")
        blocked(member, target)
        reissued = command("restore")
        assert (
            reissued["grant_id"] != restored["grant_id"]
            and reissued["version"] == restored["version"]
        )
        ask(member, reissued["version"])
    records = [
        "root_task",
        "task",
        "attempt",
        "revision",
        "event",
        "model_call",
        "model_binding",
        "preset_receiver",
    ]
    for table in records:
        rows = sql(f"select to_jsonb(r)::text from {table} r")
        assert CREDENTIAL not in rows and invitation["invite_token"] not in rows
    assert (
        sql(
            "select count(*) from model_call c join model_binding b using (scope_id,binding_ref) "
            "join preset_receiver p using (scope_id,resource_id,version) where c.mode='live'"
        )
        == "3"
    )
    assert accepted() == 7
    print(
        "PASS model_probes=4 generated=3 received_preset_bindings=3 plaintext_credentials=0",
        flush=True,
    )


if __name__ == "__main__":
    exercise()
