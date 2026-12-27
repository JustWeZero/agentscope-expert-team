import os
import secrets
import time
from unittest.mock import patch

import httpx
import psycopg
from browser import capture, click, counts, fill, home, request_info
from playwright.async_api import async_playwright, expect

from app import identity


def check(client, emit, path, status, body=None, code=None, **options):
    r = client.request(
        "POST" if body is not None else "GET", "/api/v1/" + path, json=body, **options
    )
    actual = r.json() if r.content else {}
    assert r.status_code == status, (
        path,
        r.status_code,
        actual.get("error", {}).get("code"),
    )
    assert r.headers["cache-control"] == "no-store"
    if code:
        error = actual["error"]
        assert (
            error["code"] == code and error["request_id"] == r.headers["x-request-id"]
        )
        assert set(error) == {"code", "message", "request_id"}
        assert "set-cookie" not in r.headers
        assert all(
            v not in r.text
            for k, v in (body or {}).items()
            if k in ("password", "setup_key") and v.strip()
        )
    emit(
        "api",
        path=path,
        expected=status,
        status=r.status_code,
        request_id=r.headers["x-request-id"],
        result=actual if not code else code,
    )
    return actual


def before_setup(db, c, key, emit):
    payload = {"email": "test@example.test", "password": "A1" + secrets.token_hex(20)}
    initial = check(c, emit, "system/info", 200)
    assert initial == {
        "setup_state": "required",
        "setup_key_required": True,
        "setup_email_verification_required": False,
    }
    check(c, emit, "auth/me", 401, code="unauthenticated")
    check(c, emit, "auth/login", 409, payload, "setup_required")
    check(c, emit, "auth/workspace", 401, {"workspace_id": "1"}, "unauthenticated")
    check(c, emit, "auth/setup", 403, payload, "invalid_setup_key")
    payload["setup_key"] = key
    for changes, code in [
        ({"password": " " * 16}, "invalid_password"),
        ({"password": "p" * 128 + "1"}, "invalid_password"),
        ({"password": "abcdefgh"}, "invalid_password"),
        ({"password": "12345678"}, "invalid_password"),
        ({"password": "Abc1234!"}, "invalid_password"),
        ({"password": "Abc1234 "}, "invalid_password"),
        ({"password": "字abc1234"}, "invalid_password"),
        ({"password": "abcdefg１"}, "invalid_password"),
        ({"email": "broken@"}, "invalid_email"),
        ({"is_owner": True}, "invalid_input"),
        ({"email": None}, "invalid_input"),
    ]:
        check(c, emit, "auth/setup", 422, payload | changes, code)
    for headers in [{"Origin": "https://other.example.test"}, {"X-Requested-With": ""}]:
        check(c, emit, "auth/setup", 403, payload, "unsafe_request", headers=headers)
    assert not any(counts(db).values())
    emit("setup_rejected", counts=counts(db))


def seed_member(db):
    email = "member@example.test"
    password = secrets.token_urlsafe(24)
    salt = secrets.token_bytes(16)
    with db.transaction():
        org, public = db.execute(
            "SELECT org_id,workspace_id FROM workspace WHERE kind='public'"
        ).fetchone()
        person = db.execute(
            "INSERT INTO principal(org_id) VALUES (%s) RETURNING principal_id", (org,)
        ).fetchone()[0]
        personal = db.execute(
            """INSERT INTO workspace(org_id,kind,personal_owner)
            VALUES (%s,'personal',%s) RETURNING workspace_id""",
            (org, person),
        ).fetchone()[0]
        db.execute(
            """INSERT INTO membership(org_id,principal_id,workspace_id)
            VALUES (%s,%s,%s),(%s,%s,%s)""",
            (org, person, public, org, person, personal),
        )
        db.execute(
            "INSERT INTO local_account VALUES (%s,%s,%s,%s,%s,%s)",
            (org, person, email, salt, identity.derive(password, salt), public),
        )
    return email, password


def after_setup(db, c, user, key, emit):
    email, password = user
    login = {"email": email.upper(), "password": password}
    assert check(c, emit, "system/info", 200) == {
        "setup_state": "ready",
        "setup_key_required": False,
        "setup_email_verification_required": False,
    }
    check(c, emit, "auth/setup", 409, login | {"setup_key": key}, "already_setup")
    check(
        c,
        emit,
        "auth/login",
        401,
        login | {"email": "unknown@example.test"},
        "invalid_credentials",
    )
    timings = []

    def profile(password, salt):
        start = time.perf_counter()
        result = derive(password, salt)
        timings.append((time.perf_counter() - start) * 1000)
        return result

    derive = identity.derive
    with patch.object(identity, "derive", profile):
        start = time.perf_counter()
        me = check(c, emit, "auth/login", 200, login)
        emit(
            "login_probe",
            derive_ms=timings,
            total_ms=(time.perf_counter() - start) * 1000,
        )
    assert me["email"] == email
    assert (
        check(
            c, emit, "auth/me", 200, headers={"X-Principal-Id": "99", "X-Org-Id": "99"}
        )
        == me
    )
    old = c.cookies.get("aet_session")
    stored = db.execute("""SELECT token_hash,extract(epoch FROM expires_at-issued_at),
        password_hash,salt FROM login_session JOIN local_account USING(org_id,principal_id)""").fetchone()
    assert stored[0] == identity.token_hash(old) and stored[1] == 43200
    assert stored[2] == derive(password, stored[3])
    assert check(c, emit, "auth/login", 200, login) == me
    assert old != c.cookies.get("aet_session")
    check(
        c,
        emit,
        "auth/me",
        401,
        code="unauthenticated",
        headers={"Cookie": "aet_session=" + old},
    )
    check(
        c,
        emit,
        "auth/workspace",
        422,
        {"workspace_id": "1", "principal_id": "99"},
        "invalid_input",
    )
    check(c, emit, "auth/workspace", 403, {"workspace_id": "99999"}, "forbidden")
    token = c.cookies.get("aet_session")
    check(c, emit, "auth/logout", 204, {})
    assert not c.cookies and counts(db)["sessions"] == 0
    expired = secrets.token_urlsafe(32)
    db.execute(
        """INSERT INTO login_session
        SELECT %s,org_id,principal_id,last_workspace_id,now()-interval '13 hours',now()-interval '1 hour'
        FROM local_account""",
        (identity.token_hash(expired),),
    )
    for invalid, reason in [
        (token, "logged_out"),
        (expired, "expired"),
        ("bad", "forged"),
    ]:
        emit("token_replay", reason=reason)
        headers = {"Cookie": "aet_session=" + invalid}
        check(c, emit, "auth/me", 401, code="unauthenticated", headers=headers)
        check(
            c,
            emit,
            "auth/workspace",
            401,
            {"workspace_id": me["workspace_id"]},
            "unauthenticated",
            headers=headers,
        )
    member = seed_member(db)
    for label, query, expected, constraint in [
        (
            "other_personal",
            """UPDATE local_account SET last_workspace_id=(
                SELECT last_workspace_id FROM local_account WHERE email=%(owner)s)
                WHERE email<>%(owner)s""",
            "23503",
            "local_account_org_id_last_workspace_id_principal_id_fkey",
        ),
        (
            "duplicate_email",
            """WITH new_user AS (
                INSERT INTO principal(org_id) SELECT org_id FROM organization
                RETURNING org_id,principal_id
            ), joined AS (
                INSERT INTO membership(org_id,principal_id,workspace_id)
                SELECT org_id,principal_id,workspace_id FROM new_user JOIN workspace USING(org_id)
                WHERE kind='public' RETURNING *
            )
            INSERT INTO local_account
            SELECT j.org_id,j.principal_id,a.email,a.salt,a.password_hash,j.workspace_id
            FROM joined j JOIN local_account a USING(org_id) WHERE a.email=%(owner)s""",
            "23505",
            "local_account_email_key",
        ),
        (
            "session_cross_member",
            """INSERT INTO login_session SELECT sha256('cross'),a.org_id,a.principal_id,b.last_workspace_id
            FROM local_account a,local_account b WHERE a.email<>%(owner)s AND b.email=%(owner)s""",
            "23503",
            "login_session_org_id_workspace_id_principal_id_fkey",
        ),
        (
            "session_lifetime",
            """INSERT INTO login_session(token_hash,org_id,principal_id,workspace_id,expires_at)
            SELECT sha256('long'),org_id,principal_id,last_workspace_id,now()+interval '3 days'
            FROM local_account WHERE email=%(owner)s""",
            "23514",
            "login_session_check",
        ),
    ]:
        before = counts(db)
        try:
            with db.transaction():
                db.execute(query, {"owner": email})
                raise AssertionError(label)
        except psycopg.Error as exc:
            assert (exc.sqlstate, exc.diag.constraint_name) == (expected, constraint), (
                label,
                exc.sqlstate,
                exc.diag.constraint_name,
            )
            assert counts(db) == before
            emit(
                "constraint",
                label=label,
                expected=expected,
                actual=exc.sqlstate,
                detail=exc.diag.constraint_name,
                unchanged=before,
            )
    with httpx.Client(
        base_url=c.base_url, headers={"X-Requested-With": "aet-web"}, trust_env=False
    ) as second:
        assert check(c, emit, "auth/login", 200, login) == me
        assert check(second, emit, "auth/login", 200, login) == me
        assert counts(db)["sessions"] == 2
        public = next(
            w["workspace_id"] for w in me["workspaces"] if w["kind"] == "public"
        )
        check(second, emit, "auth/workspace", 200, {"workspace_id": public})
        assert check(c, emit, "auth/me", 200) == me
        check(second, emit, "auth/logout", 204, {})
        assert (
            check(c, emit, "auth/workspace", 200, {"workspace_id": me["workspace_id"]})
            == me
        )
        check(c, emit, "auth/logout", 204, {})
        assert counts(db)["sessions"] == 0
        emit("independent_sessions", expired_removed=True, logged_out=2)
    return member


async def verify_isolation(url, db, user, member, out, emit):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        owner, other = await browser.new_page(), await browser.new_page()
        identities = []
        for page, account, kind in [
            (owner, user, "个人空间"),
            (other, member, "公共空间"),
        ]:
            await page.goto(url)
            await fill(page, *account)
            response = await click(page, "login")
            await home(page, account[0], kind)
            ctx = await response.json()
            assert ctx["email"] == account[0] and ctx["is_owner"] == (page == owner)
            assert (await page.request.get(url + "/api/v1/auth/me")).status == 200
            cookies = await page.context.cookies()
            assert (
                len(cookies) == 1
                and cookies[0]["httpOnly"]
                and cookies[0]["sameSite"] == "Strict"
            )
            assert not await page.evaluate(
                "document.cookie || localStorage.length || sessionStorage.length"
            )
            identities.append(ctx)
            emit("isolated_login", context=ctx, **request_info(response))
        a, b = identities
        assert a["principal_id"] != b["principal_id"]
        public = b["workspace_id"]
        personal = next(
            w["workspace_id"] for w in b["workspaces"] if w["kind"] == "personal"
        )
        for page, ctx, foreign in [(owner, a, personal), (other, b, a["workspace_id"])]:
            assert foreign not in [w["workspace_id"] for w in ctx["workspaces"]]
            response = await page.evaluate(
                """async wid=>{
                const r=await fetch('/api/v1/auth/workspace',{method:'POST',headers:{
                'Content-Type':'application/json','X-Requested-With':'aet-web'},
                body:JSON.stringify({workspace_id:wid})})
                return [r.status,await r.json()]
            }""",
                foreign,
            )
            assert response[0] == 403 and response[1]["error"]["code"] == "forbidden"
            assert await (await page.request.get(url + "/api/v1/auth/me")).json() == ctx
            emit(
                "cross_space",
                actor=ctx["principal_id"],
                target=foreign,
                response=response,
            )
        await click(owner, "workspace", "space-public")
        await home(owner, user[0], "公共空间")
        await home(other, member[0], "公共空间")
        for page, unrelated in [(other, user[0]), (owner, member[0])]:
            assert unrelated not in await page.locator("body").inner_text()
        await capture(other, out, "member")
        await click(other, "workspace", "space-personal")
        await home(other, member[0], "个人空间")
        db.execute(
            "UPDATE membership SET enabled=false WHERE workspace_id=%s", (personal,)
        )
        await other.reload()
        await home(other, member[0], "公共空间")
        await expect(other.get_by_test_id("space-personal")).not_to_be_visible()
        await click(other, "logout", "logout")
        await fill(other, *member)
        login = await click(other, "login")
        assert (await login.json())["workspace_id"] == public
        await home(other, member[0], "公共空间")
        emit("revoked_fallback", revoked=personal, landed=public, **request_info(login))
        db.execute(
            "UPDATE membership SET enabled=false WHERE principal_id=%s",
            (b["principal_id"],),
        )
        await other.reload()
        await expect(other.get_by_test_id("error")).to_be_visible()
        await expect(other.get_by_test_id("home")).not_to_be_visible()
        denied = await other.request.get(url + "/api/v1/auth/me")
        assert denied.status == 403
        emit("all_revoked", status=denied.status, error=await denied.json())
        await owner.reload()
        await home(owner, user[0], "公共空间")
        await browser.close()


async def verify_recovery(url, db, out, emit):
    payload = {"email": "demo@example.test", "password": "a1" + secrets.token_hex(63)}
    with httpx.Client(
        base_url=url, headers={"X-Requested-With": "aet-web"}, trust_env=False
    ) as c:
        check(c, emit, "auth/setup", 503, payload, "setup_key_unavailable")
        assert not any(counts(db).values())
        with patch.dict(os.environ, ALLOW_KEYLESS_SETUP="1"):
            assert not check(c, emit, "system/info", 200)["setup_key_required"]
            check(c, emit, "auth/setup", 201, payload)
        # A committed missing membership is distinct from revocation or an empty database.
        db.execute(
            "DELETE FROM membership USING workspace w WHERE w.workspace_id=membership.workspace_id AND w.kind='personal'"
        )
        damaged = counts(db)
        assert check(c, emit, "system/info", 200)["setup_state"] == "recovery"
        for path in ["auth/login", "auth/setup"]:
            check(c, emit, path, 409, payload, "recovery")
        check(c, emit, "auth/me", 409, code="recovery")
        assert counts(db) == damaged
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            page = await browser.new_page()
            await page.goto(url)
            await expect(page.get_by_test_id("recovery")).to_be_visible()
            assert await page.locator("input").count() == 0
            await capture(page, out, "recovery")
            db.execute(
                "INSERT INTO membership(org_id,workspace_id,principal_id) SELECT org_id,workspace_id,personal_owner FROM workspace WHERE kind='personal'"
            )
            await page.get_by_role("button", name="重新检查").click()
            await expect(page.get_by_test_id("login")).to_be_visible()
            await browser.close()
        emit(
            "repaired",
            damaged=damaged,
            after=counts(db),
            state=check(c, emit, "system/info", 200)["setup_state"],
        )
