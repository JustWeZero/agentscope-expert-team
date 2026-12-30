"""Race the production browser form and a direct HTTP call over one invitation."""

import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from statistics import median

from playwright.sync_api import expect, sync_playwright

from auth import credentials, ledger, pause, release, request, resume, wait_blocked
from lab import OUT, client, environment
from browser import counts

TIMING = """
window.addEventListener("click", event => {
    if (!event.target.closest('[data-testid=submit]')) return
    performance.mark("submit")
    function frame() {
        const section = document.querySelector('[data-testid=home]')
        if (section?.getAttribute('aria-busy') === 'false' &&
            section.querySelector('[data-testid=current-space]')?.innerText === '公共空间' &&
            !section.querySelector('[data-testid=logout]').disabled)
            performance.mark('usable')
        else requestAnimationFrame(frame)
    }
    requestAnimationFrame(frame)
}, true)
"""


def screenshot(page, directory, name, mask=None):
    for suffix, width, height in [("", 1366, 850), ("-narrow", 390, 844)]:
        page.set_viewport_size({"width":width, "height":height})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(
            path=directory / f"{name}{suffix}.png", full_page=True, animations="disabled",
            mask=mask or [], mask_color="#cdd9db",
        )
    page.set_viewport_size({"width":1366, "height":850})


def button(page, name):
    return page.get_by_role("button", name=name, exact=True)


def fill(page, user):
    page.get_by_test_id("email").fill(user["email"])
    page.get_by_test_id("password").fill(user["password"])


def change(owner, mode):
    owner.get_by_label("注册方式").select_option(mode)
    with owner.expect_response("**/api/v1/auth/registration") as pending:
        button(owner, "保存").click()
    assert pending.value.status == 200 and pending.value.json() == {"mode":mode}
    expect(owner.get_by_text("已保存注册方式")).to_be_visible()


def timed(page, response, emit, case):
    assert response.status == 201 and response.json()["role"] == "member"
    page.wait_for_function("performance.getEntriesByName('usable').length")
    result = page.evaluate("""() => {
        const [r] = performance.getEntriesByName(location.origin + '/api/v1/auth/register')
        return [performance.getEntriesByName('submit')[0].startTime,
            r.requestStart, r.responseStart, r.responseEnd,
            performance.getEntriesByName('usable')[0].startTime]
    }""")
    assert sorted(result) == result
    start, sent, _, end, ready = result
    emit(case, request_id=response.headers["x-request-id"], timeline=result,
         interaction_ms=ready-start, request_ms=end-sent)
    return ready-start, end-sent


def default_signup(browser, url, emit, owner, directory):
    page = browser.new_page()
    page.add_init_script(TIMING)
    page.goto(url)
    expect(button(page, "注册新账号")).to_be_visible()
    screenshot(page, directory, "signup")
    button(page, "注册新账号").click()
    user = credentials("first")
    fill(page, user)
    with page.expect_response("**/api/v1/auth/register") as pending:
        page.get_by_test_id("submit").click()
    timed(page, pending.value, emit, "default_signup")
    signed = pending.value.json()
    assert signed["email"] == user["email"] and not signed["is_owner"]
    assert signed["workspace_id"] == owner["workspace_id"]
    assert signed["workspaces"][0] == owner["workspaces"][0]
    assert signed["workspaces"][1] != owner["workspaces"][1]
    expect(page.get_by_role("button", name="注册与邀请", exact=True, include_hidden=True)).to_have_count(0)
    page.get_by_role("button", name="切换工作空间", exact=True).click()
    page.get_by_test_id("space-personal").click()
    expect(page.get_by_test_id("current-space")).to_have_text("个人空间")
    page.get_by_test_id("logout").click()
    fill(page, user)
    with page.expect_response("**/api/v1/auth/login") as login:
        page.get_by_test_id("submit").click()
    expect(page.get_by_test_id("current-space")).to_have_text("个人空间")
    assert login.value.json()["workspace_id"] == signed["workspaces"][1]["workspace_id"]
    emit("remembered", initial=signed, owner_public=owner["workspace_id"],
         relogin_space=login.value.json()["workspace_id"], login_id=login.value.headers["x-request-id"])
    page.get_by_test_id("logout").click()
    expect(page.get_by_test_id("login")).to_be_visible()
    page.close()


def race(url, db, emit, guest, api, user, number, secret):
    fill(guest, user)
    guest.get_by_test_id("invite-token").fill(secret)
    pause(db)
    with guest.expect_response("**/api/v1/auth/register") as browser_response:
        guest.get_by_test_id("submit").click()
        with ThreadPoolExecutor(1) as pool:
            try:
                winner = wait_blocked(db, db.info.backend_pid)
                contender = pool.submit(
                    request, emit, api, "register", 403, user | {"invite_token":secret}, "invalid_invite",
                )
                loser = wait_blocked(db, winner)
                emit("race", browser_backend=winner, waiting_api_backend=loser, invitation_id=number)
            finally:
                release(db)
            contender.result()
    resume(db)
    timed(guest, browser_response.value, emit, "contended")
    assert browser_response.value.json()["email"] == user["email"]
    expect(guest.get_by_role("button", name="注册与邀请", exact=True, include_hidden=True)).to_have_count(0)
    assert "aet_session" not in api.cookies
    ledger(db, emit, number, 1)
    assert counts(db) == dict(
        organizations=1, principals=3, owners=1, accounts=3, workspaces=4, memberships=6, sessions=2,
    )
    assert guest.url == url + "/"
    assert guest.evaluate("localStorage.length + sessionStorage.length") == 0


def verify(name):
    directory = OUT / name
    directory.mkdir()
    with (
        environment(name) as (url, db, key, emit),
        client(url) as api,
        sync_playwright() as playwright,
    ):
        browser = playwright.chromium.launch()
        emit("workload", browser=browser.version, peer="httpx", external_requests=0)
        owner = browser.new_page()
        owner.set_default_timeout(10000)
        owner.add_init_script("""
            Object.defineProperty(navigator,'clipboard',{
                value:{writeText:async text=>{window.testClipboard=text}}
            })
        """)
        owner.goto(url)
        fill(owner, credentials("owner"))
        owner.get_by_test_id("setup_key").fill(key)
        with owner.expect_response("**/api/v1/auth/setup") as setup:
            owner.get_by_test_id("submit").click()
        default_signup(browser, url, emit, setup.value.json(), directory)
        group = owner.locator("aside summary", has_text="空间管理")
        if not group.evaluate("el => el.parentElement.open"):
            group.click()
        button(owner, "注册与邀请").click()
        expect(owner.get_by_label("注册方式")).to_have_value("open")
        change(owner, "invite_only")
        user = credentials("invited")
        owner.get_by_label("受邀邮箱").fill(user["email"])
        screenshot(owner, directory, "manager")
        with owner.expect_response("**/api/v1/auth/invitations") as pending:
            button(owner, "生成邀请码").click()
        assert pending.value.status == 201
        issued = pending.value.json()
        number = issued["invitation_id"]
        elapsed = datetime.fromisoformat(issued["expires_at"]) - datetime.fromisoformat(issued["issued_at"])
        assert elapsed.total_seconds() == 86400
        assert issued["email"] == user["email"] and issued["role"] == "member"
        expect(owner.locator("#issued-token")).to_have_count(1)
        button(owner, "复制").click()
        expect(button(owner, "已复制")).to_be_visible()
        secret = owner.evaluate("window.testClipboard")
        assert secret == issued["invite_token"]
        emit("invitation", invitation_id=number, email=user["email"], role=issued["role"],
             issued_at=issued["issued_at"], expires_at=issued["expires_at"],
             clipboard="browser write intercepted", request_id=pending.value.headers["x-request-id"])
        screenshot(owner, directory, "copy", [owner.locator("#issued-token")])
        button(owner, "完成").click()
        expect(owner.locator("#issued-token")).to_have_count(0)
        guest = browser.new_page()
        guest.add_init_script(TIMING)
        guest.goto(url)
        button(guest, "使用邀请码注册").click()
        screenshot(guest, directory, "register")
        race(url, db, emit, guest, api, user, number, secret)
        guest.get_by_test_id("logout").click()
        button(guest, "使用邀请码注册").click()
        fill(guest, user)
        guest.get_by_test_id("invite-token").fill(secret)
        with guest.expect_response("**/api/v1/auth/register") as replay:
            guest.get_by_test_id("submit").click()
        assert replay.value.status == 403 and replay.value.json()["error"]["code"] == "invalid_invite"
        expect(guest.get_by_role("alert")).to_contain_text("邀请码无效")
        ledger(db, emit, number, 1)
        change(owner, "closed")
        with guest.expect_response("**/api/v1/auth/register") as stale:
            guest.get_by_test_id("submit").click()
        assert stale.value.status == 403 and stale.value.json()["error"]["code"] == "registration_closed"
        expect(guest.get_by_text("当前已关闭注册")).to_be_visible()
        expect(button(guest, "使用邀请码注册")).to_have_count(0)
        emit("stale_form", result="registration_closed", request_id=stale.value.headers["x-request-id"])
        screenshot(guest, directory, "closed")
        fill(guest, user)
        guest.get_by_test_id("submit").click()
        expect(guest.get_by_test_id("current-space")).to_have_text("公共空间")
        emit("closed_login", result="public", totals=counts(db))
        guest.close()
        change(owner, "open")
        samples = []
        for i in range(5):
            page = browser.new_page()
            page.add_init_script(TIMING)
            page.goto(url)
            button(page, "注册新账号").click()
            new = credentials("public" + str(i))
            fill(page, new)
            with page.expect_response("**/api/v1/auth/register") as pending:
                page.get_by_test_id("submit").click()
            samples.append(timed(page, pending.value, emit, "open_registration"))
            assert pending.value.json()["email"] == new["email"]
            page.close()
        for key, values in zip(("interaction_ms", "request_ms"), zip(*samples)):
            emit("registration_summary", metric=key, n=len(values), minimum=min(values),
                 maximum=max(values), median=median(values))
        ledger(db, emit, number, 1)
        assert counts(db)["owners"] == 1 and counts(db)["accounts"] == 8
        browser.close()


if __name__ == "__main__":
    verify(sys.argv[1])
