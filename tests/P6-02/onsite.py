"""End-to-end role, routing, failure and recovery checks on the startup.py site."""

import json
import time
from uuid import uuid4

from playwright.sync_api import sync_playwright
from startup import BASE, OUT, SITE, check, compose, run, sql

API = BASE + "api/v1/"
ACCOUNTS = json.loads((SITE / "accounts").read_text())
CREDENTIAL = (SITE / "peer/credential").read_text()
PROJECT = (SITE / "project").read_text()
INSTALL = (SITE / "secrets/setup_key").read_text()
HEADERS = {"X-Requested-With": "aet-web"}


def request(page, path, body=None, status=200, key=None):
    headers = HEADERS | ({"Idempotency-Key": key} if key else {})
    response = page.request.fetch(
        API + path,
        method="POST" if body is not None else "GET",
        data=body,
        headers=headers,
    )
    assert response.status == status, (
        path,
        response.status,
        response.headers.get("x-request-id"),
    )
    assert CREDENTIAL not in response.text() and INSTALL not in response.text()
    return response.json()


def account(browser, role, owner=None):
    page = browser.new_page(viewport={"width": 1360, "height": 970})
    page.set_default_timeout(15000)
    data = ACCOUNTS[role]
    if role == "owner" and check("api/v1/system/info")["setup_state"] == "required":
        request(page, "auth/setup", dict(data, setup_key=INSTALL), 201)
    elif role != "owner" and not sql(
        f"select 1 from local_account where email='{role}@example.test'"
    ):
        invitation = request(
            owner, "auth/invitations", {"email": data["email"], "role": role}, 201
        )
        request(
            page,
            "auth/register",
            dict(data, invite_token=invitation["invite_token"]),
            201,
        )
    else:
        request(page, "auth/login", data)
    assert request(page, "auth/me")["role"] == role
    page.goto(BASE)
    page.get_by_test_id("home").wait_for()
    page.get_by_role("button", name="用量", exact=True).wait_for()
    button = page.get_by_role("button", name="运行状态", exact=True)
    if role == "member":
        assert button.count() == 0
        assert request(page, "operations", status=403)["error"]["code"] == "forbidden"
        page.screenshot(path=OUT / "member.png")
    else:
        button.click()
        page.get_by_text("执行服务就绪", exact=True).wait_for()
        assert request(page, "operations")["pools"] == 2
    return page


def bind(owner, member):
    models = request(owner, "space-models")["models"]
    if models:
        draft = models[0]
    else:
        draft = request(
            owner,
            "space-models",
            {
                "provider": "internal",
                "credential": CREDENTIAL,
                "model": "team/fixed:7b",
                "protocol": "chat",
                "context_limit": 2048,
                "max_output_tokens": 384,
                "temperature": 0,
            },
            201,
        )
    path = "space-models/" + draft["id"]
    version = {"version": draft["version"]}
    if draft["status"] != "published":
        result = request(owner, path + "/verify", version)
        assert result["status"] == "verified", result.get("reason")
        assert request(owner, path + "/publish", version)["status"] == "published"
    return request(member, path + "/bind", version)


def attempt_counts():
    return [
        int(x)
        for x in sql("""
        select (select count(*) from attempt),
        count(transmitted_at),count(claimed_at),count(started_at) from scheduler_dispatch_timing
    """).split("|")
    ]


def accepted():
    return run("docker", "logs", PROJECT + "-model").count("accepted")


def refresh(owner, label, name):
    with owner.expect_response(API + "operations"):
        owner.get_by_role("button", name="刷新", exact=True).click()
    owner.locator('.report[aria-busy="false"]').wait_for()
    owner.get_by_text(label, exact=True).wait_for()
    owner.get_by_role("dialog").screenshot(path=OUT / (name + ".png"))


def dispatch(owner, member):
    target = bind(owner, member)
    body = dict(
        target, command="submit", message="PRIVATE_PROMPT_MARKER 只回答三加四的和。"
    )
    key = uuid4().hex
    before = attempt_counts()
    posts = accepted()
    result = request(member, "tasks", body, key=key)
    path = "tasks/" + result["root_id"]
    for _ in range(90):
        state = request(member, path)
        if state["state"] not in ("active", "ready", "running"):
            break
        time.sleep(0.5)
    assert state["state"] == "done" and "7" in state["answer"], state["state"]
    after = attempt_counts()
    assert [a - b for a, b in zip(after, before)] == [1, 1, 1, 1]
    assert accepted() == posts + 1
    healthy = request(owner, "operations")
    assert healthy["usage"]["slow"] >= 1 and healthy["ready"]
    if healthy["usage"]["unreported"] == healthy["usage"]["calls"]:
        assert healthy["usage"]["input_tokens"] is None
        assert healthy["usage"]["output_tokens"] is None
    refresh(owner, "执行服务就绪", "ready")
    compose("stop", "worker")
    try:
        blocked = request(owner, "operations")
        assert not blocked["ready"] and blocked["pools"] == 1 and blocked["slots"] == 1
        assert not blocked["routes_ready"] and not blocked["queues"][0]["compatible"]
        assert check("healthz") == {"alive": True}
        assert check("readyz", 503) == {"ready": False}
        refresh(owner, "执行受限", "blocked")
        assert request(member, "tasks", body, key=key) == result
        assert request(member, path)["answer"] == state["answer"]
        denied = request(member, "tasks", body, 503, key=uuid4().hex)
        assert denied["error"]["code"] == "executor_unavailable"
        time.sleep(1.5)
        assert after == attempt_counts() and accepted() == posts + 1
    finally:
        compose("up", "-d", "--wait", "--pull", "never", "--no-deps", "worker")
    assert check("readyz")["ready"]
    refresh(owner, "执行服务就绪", "recovered")
    return {
        "healthy": healthy,
        "blocked": blocked,
        "denied": denied["error"]["code"],
        "attempts_before": before,
        "attempts_healthy": after,
        "attempts_blocked": attempt_counts(),
        "peer_before": posts,
        "peer_after": accepted(),
        "replay": True,
        "recovered": True,
    }


def verify():
    assert check("readyz")["ready"]
    with sync_playwright() as play:
        browser = play.chromium.launch(args=["--disable-background-networking"])
        owner = account(browser, "owner")
        admin = account(browser, "admin", owner)
        member = account(browser, "member", owner)
        admin.get_by_role("dialog").screenshot(path=OUT / "admin.png")
        assert (
            request(
                member, "auth/setup", dict(ACCOUNTS["member"], setup_key=INSTALL), 409
            )["error"]["code"]
            == "already_setup"
        )
        evidence = dispatch(owner, member)
        browser.close()
    logs = compose("logs", "--no-color")
    assert "route=/api/v1/operations status=200" in logs
    assert '"outcome": "done"' in logs
    sensitive = [CREDENTIAL, "PRIVATE_REASON_MARKER", "PRIVATE_PROMPT_MARKER"]
    sensitive.extend(data["password"] for data in ACCOUNTS.values())
    sensitive.extend(
        p.read_text()
        for p in (SITE / "secrets").iterdir()
        if p.name not in ("ca.pem", "callbacks")
    )
    assert not any(value in logs + json.dumps(evidence) for value in sensitive)
    evidence.update(
        roles={"owner": 200, "admin": 200, "member": 403},
        repeated_setup=409,
        leaked_markers=0,
        trace=True,
    )
    (OUT / "acceptance.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf8"
    )
    print("verified roles, dispatch, blocked route, recovery and log redaction")


if __name__ == "__main__":
    verify()
