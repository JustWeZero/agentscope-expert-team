"""P1-07. Use only with the runner's empty, disposable PostgreSQL database."""

import asyncio
import secrets
from statistics import median

from playwright.async_api import async_playwright, expect


async def fill(page, email, password, key=None):
    await page.get_by_test_id("email").fill(email)
    await page.get_by_test_id("password").fill(password)
    if key is not None:
        await page.get_by_test_id("setup_key").fill(key)


async def click(page, endpoint, button="submit"):
    if endpoint == "workspace":
        await page.get_by_role("button", name="切换工作空间", exact=True).click()
    await page.evaluate("""() => {
        window.interaction = null
        document.addEventListener('click', () => {
            const click = performance.now()
            function check() {
                if (!document.querySelector('section[aria-busy="false"]')) {
                    requestAnimationFrame(check)
                    return
                }
                window.interaction = {click, ready: performance.now()}
            }
            requestAnimationFrame(check)
        }, {once:true, capture:true})
    }""")
    async with page.expect_response(f"**/api/v1/auth/{endpoint}") as pending:
        await page.get_by_test_id(button).click()
    await page.wait_for_function("window.interaction !== null")
    return await pending.value


async def elapsed(page):
    return await page.evaluate("interaction.ready - interaction.click")


def request_info(response):
    return {
        "status": response.status,
        "request_id": response.headers["x-request-id"],
    }


async def rejected(page, response, status, code, view, emit):
    error = (await response.json())["error"]
    assert (response.status, error["code"]) == (status, code)
    assert error["request_id"] == response.headers["x-request-id"]
    await expect(page.get_by_test_id(view)).to_be_visible()
    await expect(page.get_by_test_id("error")).to_be_visible()
    if code != "already_setup":
        await expect(page.get_by_test_id("error")).to_contain_text(error["message"])
    await expect(page.get_by_test_id("submit")).to_be_enabled()
    assert not any(c["name"] == "aet_session" for c in await page.context.cookies())
    emit(
        "browser_rejected",
        code=code,
        view=view,
        click_ms=await elapsed(page),
        **request_info(response),
    )


async def home(page, email, space):
    await expect(page.get_by_test_id("home")).to_contain_text(email)
    await expect(page.get_by_test_id("current-space")).to_contain_text(space)
    await expect(page.get_by_test_id("logout")).to_be_enabled()


async def logout(page, db, emit):
    response = await click(page, "logout", "logout")
    assert response.status == 204
    await expect(page.get_by_test_id("login")).to_be_visible()
    assert not any(c["name"] == "aet_session" for c in await page.context.cookies())
    sessions = db.execute("SELECT count(*) FROM login_session").fetchone()[0]
    assert sessions == 0
    emit(
        "browser_logout",
        sessions=sessions,
        click_ms=await elapsed(page),
        **request_info(response),
    )


async def capture(page, out, name):
    await page.mouse.move(0, 0)
    for suffix, width, height in [("", 1366, 850), ("-narrow", 390, 844)]:
        await page.set_viewport_size({"width": width, "height": height})
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        await page.screenshot(
            path=out / f"{name}{suffix}.png", full_page=True, animations="disabled"
        )
    await page.set_viewport_size({"width": 1366, "height": 850})


def counts(db):
    return db.execute("""
        SELECT json_build_object(
          'organizations', (SELECT count(*) FROM organization),
          'principals', (SELECT count(*) FROM principal),
          'owners', (SELECT count(*) FROM principal WHERE is_owner),
          'accounts', (SELECT count(*) FROM local_account),
          'workspaces', (SELECT count(*) FROM workspace),
          'memberships', (SELECT count(*) FROM membership),
          'sessions', (SELECT count(*) FROM login_session))
    """).fetchone()[0]


async def blocked_setup(db, pages, emit):
    # The first transaction waits in the AFTER INSERT trigger. In the race,
    # the other browser must also be in PostgreSQL, waiting behind that writer.
    async with asyncio.TaskGroup() as group:
        with db.transaction():
            db.execute("SELECT pg_advisory_xact_lock(107, 1)")
            posts = [group.create_task(click(page, "setup")) for page in pages]
            async with asyncio.timeout(10):
                while True:
                    pair = db.execute("""
                        SELECT a.pid, b.pid FROM pg_locks a
                        LEFT JOIN pg_locks b ON b.locktype='advisory' AND NOT b.granted
                            AND a.pid = ANY(pg_blocking_pids(b.pid))
                        WHERE a.locktype='advisory' AND NOT a.granted
                          AND a.classid=107 AND a.objid=1 AND a.objsubid=2
                          AND pg_backend_pid() = ANY(pg_blocking_pids(a.pid))
                    """).fetchone()
                    if pair and (len(posts) == 1 or pair[1] is not None):
                        break
                    await asyncio.sleep(0.02)
            if len(posts) == 1:
                terminated = db.execute(
                    "SELECT pg_terminate_backend(%s, 5000)", (pair[0],)
                ).fetchone()[0]
                assert terminated
            emit(
                "browser_barrier",
                after="login_session",
                writer=pair[0],
                waiter=pair[1],
                terminated=len(posts) == 1,
            )
    return [post.result() for post in posts]


async def initialize(pages, url, db, key, out, emit):
    users = [
        ("alice@example.test", "A1" + secrets.token_hex(3)),
        ("bob@example.test", "b2" + secrets.token_hex(3)),
    ]
    for page in pages:
        async with page.expect_response("**/api/v1/system/info") as info:
            await page.goto(url)
        response = await info.value
        assert response.status == 200
        assert (await response.json())["setup_state"] == "required"
        await expect(page.get_by_test_id("setup")).to_be_visible()
        emit("browser_setup", state="required", **request_info(response))
    page = pages[0]
    await capture(page, out, "setup")
    await fill(page, *users[0], "")
    await rejected(
        page, await click(page, "setup"), 403, "invalid_setup_key", "setup", emit
    )
    await fill(page, *users[0], key + "x")
    await rejected(
        page, await click(page, "setup"), 403, "invalid_setup_key", "setup", emit
    )
    await fill(page, users[0][0], "a" + "1" * 6, key)
    await rejected(
        page, await click(page, "setup"), 422, "invalid_password", "setup", emit
    )
    assert not any(counts(db).values())

    db.execute("""
        CREATE FUNCTION public.pause_session() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(107, 1);
            RETURN NEW;
        END $$;
        CREATE TRIGGER pause_session AFTER INSERT ON login_session
            FOR EACH ROW EXECUTE FUNCTION public.pause_session()
    """)
    try:
        await fill(page, *users[0], key)
        (interrupted,) = await blocked_setup(db, [page], emit)
        await rejected(page, interrupted, 503, "unavailable", "setup", emit)
        remaining = counts(db)
        emit("browser_rollback", counts=remaining)
        assert not any(remaining.values())
        await page.screenshot(
            path=out / "interrupted.png",
            full_page=True,
            mask_color="#dee5ea",
            mask=[page.get_by_test_id(field) for field in ("password", "setup_key")],
        )
        for page, user in zip(pages, users, strict=True):
            await fill(page, *user, key)
        responses = await blocked_setup(db, pages, emit)
    finally:
        db.execute(
            "DROP TRIGGER pause_session ON login_session; DROP FUNCTION public.pause_session()"
        )

    statuses = [response.status for response in responses]
    emit(
        "browser_race",
        attempts=[
            dict(email=email, **request_info(r))
            for (email, _), r in zip(users, responses, strict=True)
        ],
    )
    assert sorted(statuses) == [201, 409]
    winner = statuses.index(201)
    loser = 1 - winner
    await rejected(pages[loser], responses[loser], 409, "already_setup", "login", emit)
    await pages[loser].screenshot(path=out / "conflict.png", full_page=True)
    page = pages[winner]
    email, password = users[winner]
    await home(page, email, "公共空间")
    state = counts(db)
    rows = db.execute("""
        SELECT p.org_id, p.principal_id, a.email, w.kind, w.workspace_id, w.personal_owner
        FROM principal p JOIN local_account a USING(org_id,principal_id)
        JOIN membership m USING(org_id,principal_id)
        JOIN workspace w USING(org_id,workspace_id)
        JOIN login_session s ON (s.org_id,s.principal_id,s.workspace_id) =
            (a.org_id,a.principal_id,a.last_workspace_id)
        WHERE p.is_owner AND m.enabled
        ORDER BY w.kind DESC
    """).fetchall()
    emit(
        "browser_persisted",
        counts=state,
        memberships=rows,
        click_ms=await elapsed(page),
    )
    assert state == {
        "organizations": 1,
        "principals": 1,
        "owners": 1,
        "accounts": 1,
        "workspaces": 2,
        "memberships": 2,
        "sessions": 1,
    }
    ctx = await responses[winner].json()
    org, owner, public = (
        int(ctx[k]) for k in ("org_id", "principal_id", "workspace_id")
    )
    assert ctx["is_owner"] and ctx["email"] == email
    spaces = {w["kind"]: int(w["workspace_id"]) for w in ctx["workspaces"]}
    assert len(ctx["workspaces"]) == 2 and spaces["public"] == public
    personal = spaces["personal"]
    assert rows == [
        (org, owner, email, "public", public, None),
        (org, owner, email, "personal", personal, owner),
    ]
    assert db.execute("SELECT workspace_id FROM login_session").fetchone() == (public,)
    await capture(page, out, "home")
    await logout(page, db, emit)
    await capture(page, out, "login")
    await fill(page, email, password + "x")
    await rejected(
        page, await click(page, "login"), 401, "invalid_credentials", "login", emit
    )
    await fill(page, email, password)
    response = await click(page, "login")
    assert response.status == 200
    await home(page, email, "公共空间")
    emit("browser_login", workspace_id=public, **request_info(response))
    response = await click(page, "workspace", "space-personal")
    assert response.status == 200 and (await response.json())["workspace_id"] == str(
        personal
    )
    await home(page, email, "个人空间")
    emit(
        "browser_switch",
        workspace_id=personal,
        click_ms=await elapsed(page),
        **request_info(response),
    )
    await capture(page, out, "personal")
    await logout(page, db, emit)
    return email, password


# Mark the first usable frame inside Chromium. Python polling, assertions
# and screenshot encoding must not extend the recorded interaction times.
TIMELINE = """
const find = id => document.querySelector('[data-testid="' + id + '"]')
const usable = id => {
    const element = find(id)
    return element?.checkVisibility({visibilityProperty: true, opacityProperty: true})
        && !element.matches(':disabled')
}
window.addEventListener('click', e => {
    if (find('submit')?.contains(e.target)) performance.mark('login-click')
}, true)
function frame() {
    if (usable('logout') && find('current-space')?.innerText.includes('个人空间')) {
        performance.mark('home-ready')
        return
    }
    if (usable('email') && usable('password') && usable('submit')
            && !performance.getEntriesByName('login-ready').length) {
        performance.mark('login-ready')
    }
    requestAnimationFrame(frame)
}
requestAnimationFrame(frame)
"""


async def navigate(context, url, reopen):
    page = await context.new_page()
    async with (
        page.expect_response("**/api/v1/system/info") as info,
        page.expect_response("**/api/v1/auth/me") as me,
    ):
        await page.goto(url)
    system, identity = await info.value, await me.value
    assert system.status == 200 and (await system.json())["setup_state"] == "ready"
    assert identity.status == (200 if reopen else 401)
    mark = "home-ready" if reopen else "login-ready"
    await page.wait_for_function(
        "m => performance.getEntriesByName(m).length", arg=mark
    )
    ready = await page.evaluate(
        "m => performance.getEntriesByName(m)[0].startTime", mark
    )
    return page, ready, {"info": request_info(system), "me": request_info(identity)}


async def samples(browser, url, db, user, emit):
    timings = []
    for trial in range(1, 6):
        context = await browser.new_context()
        await context.add_init_script(TIMELINE)
        page, first, opening = await navigate(context, url, False)
        await fill(page, *user)
        login = await click(page, "login")
        assert login.status == 200
        await home(page, user[0], "个人空间")
        await page.wait_for_function(
            "performance.getEntriesByName('home-ready').length"
        )
        timeline = await page.evaluate("""() => {
            const [r] = performance.getEntriesByName(location.origin + '/api/v1/auth/login')
            return {
                click: performance.getEntriesByName('login-click')[0].startTime,
                request: r.requestStart, headers: r.responseStart, end: r.responseEnd,
                ready: performance.getEntriesByName('home-ready')[0].startTime
            }
        }""")
        assert list(timeline.values()) == sorted(timeline.values())
        await page.close()
        page, reopened, reopening = await navigate(context, url, True)
        await home(page, user[0], "个人空间")
        times = {
            "first_open_ms": first,
            "login_ms": timeline["ready"] - timeline["click"],
            "login_response_ms": timeline["end"] - timeline["request"],
            "reopen_ms": reopened,
        }
        timings.append(times)
        emit(
            "browser_sample",
            trial=trial,
            first=opening,
            login=request_info(login),
            login_timeline_ms=timeline,
            reopen=reopening,
            **times,
        )
        for kind, space in [("public", "公共空间"), ("personal", "个人空间")]:
            response = await click(page, "workspace", "space-" + kind)
            assert response.status == 200
            await home(page, user[0], space)
            times[kind + "_ms"] = await elapsed(page)
            emit(
                "browser_selection",
                trial=trial,
                target=kind,
                click_ms=times[kind + "_ms"],
                **request_info(response),
            )
        await logout(page, db, emit)
        times["logout_ms"] = await elapsed(page)
        await context.close()
    for metric in timings[0]:
        values = [t[metric] for t in timings]
        emit(
            "browser_summary",
            metric=metric,
            n=len(values),
            median=median(values),
            minimum=min(values),
            maximum=max(values),
        )


async def verify_browser(url, db, key, out, emit):
    async with async_playwright() as playwright:
        first = await playwright.chromium.launch()
        second = await playwright.chromium.launch()
        try:
            emit("browser_version", chromium=[first.version, second.version])
            pages = [await browser.new_page() for browser in (first, second)]
            user = await initialize(pages, url, db, key, out, emit)
            await second.close()
            await pages[0].close()
            await samples(first, url, db, user, emit)
            return user
        finally:
            await second.close()
            await first.close()
