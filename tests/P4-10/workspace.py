import os
import secrets
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from performance import HERE, check, credentials, environment, lab, record, root, spec, targets, warehouse, write
from verify import calls, get, publish

BASE = root(True)
DEFS = "workspace/agent-definitions"
TITLE = "智能体接入中心"
PRIVATE = "仅个人可见的绑定"
SHARED = "乙仓空间专家"


def login(browser, url, identity):
    page = browser.new_page(viewport={"width": 1280, "height": 910})
    page.set_default_timeout(12000)
    page.goto(url)
    page.get_by_test_id("email").fill(identity["email"])
    page.get_by_test_id("password").fill(identity["password"])
    page.get_by_test_id("submit").click()
    page.locator("aside summary", has_text="个人偏好").click()
    expect(page.get_by_role("button", name="个人连接", exact=True)).to_be_visible()
    page.locator("aside summary", has_text="空间管理").click()
    return page


def button(panel, name):
    return panel.get_by_role("button", name=name, exact=True)


def click(panel, name):
    button(panel, name).click()
    expect(button(panel, "关闭" + TITLE)).to_be_enabled()


def shared_connection(panel, page, peer):
    def field(name):
        return panel.get_by_label(name, exact=True)

    button(page, TITLE).click()
    field("连接名称").fill("乙仓接入")
    field("MCP 地址").fill(peer.url)
    field("服务凭据").fill(peer.token)
    click(panel, "保存草稿")
    click(panel, "只读检测")
    field("stock_agent").check()
    click(panel, "保存能力配置")
    click(panel, "只读检测")
    expect(panel).to_contain_text("检测通过")
    peer.drift("schema")
    click(panel, "只读检测")
    expect(panel).to_contain_text("新增 site")
    expect(button(panel, "发布连接")).to_be_disabled()
    expect(field("服务凭据")).to_have_value("")
    page.screenshot(path=HERE / "workspace-change.png")
    peer.drift("none")
    click(panel, "只读检测")
    field("版本名称").fill("乙仓共享核对")
    click(panel, "发布连接")
    expect(panel).to_contain_text("连接版本已发布")
    expect(panel).to_contain_text("个人引用 0 个")
    assert not calls(peer)
    assert peer.token not in panel.inner_text()
    record("G09-detect", requests=len(peer.events()),
           discovery=sum(e["method"] == "tools/list" for e in peer.events()), business=0, drift="site")


def bind(api, ref, name, base, expected=201):
    doc = {"kind": "external", "name": name, "connection": ref, "responsibilities": "只读查询"}
    return write(api, base, doc, status=expected)


def refs(api, path="agents"):
    return [item["ref"] for item in get(api, path)["options"]["connections"]]


def access(admin, member, second, account, peer, path, ref):
    assert ref in refs(member) and ref in refs(second)
    assert not get(member, BASE + "?status=draft")["items"]
    assert not get(member, BASE + "?q=other")["items"]
    public, = get(member, BASE + "?status=published&kind=mcp")["items"]
    assert get(member, path + "/versions/1") == public
    assert public["capabilities"][0]["fields"] == ["date"]
    assert all(key not in str(public) for key in (peer.url, peer.token, "credential", "draft", "impact"))
    assert all(target["kind"] != "external" for target in get(member, "chat/targets")["items"])
    assert not get(admin, root())["items"]
    private = publish(admin, peer, name="管理员的个人连接")
    assert private in refs(admin) and private not in refs(member)
    assert refs(admin, DEFS) == [ref]
    bind(admin, private, "拒绝私人连接", DEFS, 409)
    get(member, path + "/draft", 403)
    get(member, path + "/versions/1/impact", 403)
    get(admin, root() + "/" + ref["id"] + "/draft", 404)
    get(admin, root() + "/" + ref["id"] + "/versions/1", 404)
    get(admin, BASE + "/" + private["id"] + "/versions/1", 404)
    write(member, BASE, spec(peer), status=403)
    draft = get(admin, path + "/draft")
    for suffix in ("/detect", "/copy", "/publish", "/versions/1/disable"):
        write(member, path + suffix, {"name": "禁止"} if suffix in ("/copy", "/publish") else {},
              draft=draft, status=403)
    write(member, path, draft=draft, method="DELETE", status=403)
    record("G09-member", private_to_space=409, admin_only=403, wrong_origin=404, direct_target=False,
           shared_options=1, public_fields=["date"])

    other = write(admin, "spaces", {"name": "隔离空间"}, status=201)["workspace_id"]
    home = account["workspace_id"]
    check(admin.post("auth/workspace", json={"workspace_id": other}), 200)
    get(admin, path + "/draft", 404)
    get(admin, path + "/versions/1", 404)
    assert ref not in refs(admin) and ref not in refs(admin, DEFS)
    bind(admin, ref, "跨空间", DEFS, 409)
    bind(admin, ref, "跨空间", "agents", 409)
    check(admin.post("auth/workspace", json={"workspace_id": home}), 200)
    member_path = f'spaces/{home}/members/{account["principal_id"]}'
    check(admin.patch(member_path, json={"role": "admin"}), 204)
    tested = write(second, path + "/detect", draft=draft, key="before-demotion")
    check(admin.patch(member_path, json={"role": "member"}), 204)
    offset = len(peer.events())
    write(second, path + "/detect", draft=draft, key="before-demotion", status=403)
    get(second, path + "/draft", 403)
    assert get(admin, path + "/draft") == tested and len(peer.events()) == offset
    record("G09-authority", wrong_space=404, cross_binding=409, downgraded_cached_request=403, new_requests=0)

    bind(member, ref, PRIVATE, "agents")
    bind(admin, ref, SHARED, DEFS)
    impact = get(admin, path + "/versions/1/impact")
    assert impact == {"shared": 1, "personal": 1, "definitions": [SHARED]}
    assert PRIVATE not in str(get(admin, path + "/draft"))
    write(admin, path, draft=tested, method="DELETE", status=409)
    check(admin.delete(member_path), 204)
    get(second, path + "/versions/1", 403)
    fallback = get(second, "auth/me")
    assert fallback["workspace_id"] != home and ref not in refs(second)
    bind(second, ref, "旧引用", "agents", 409)
    second.headers["X-Workspace-Id"] = home
    get(second, "agents", 403)
    bind(second, ref, "旧引用", "agents", 403)
    assert len(peer.events()) == offset
    record("G09-impact", impact=impact, delete=409, removed_old_link=403, cached_binding=403,
           other_workspace_binding=409, new_requests=0)


def run():
    with (
        warehouse() as peer, targets(peer), patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32)),
        environment() as (url, db, key),
        lab.client(url) as admin, lab.client(url) as member, lab.client(url) as second,
        sync_playwright() as play,
    ):
        owner, person, other = [credentials(name) for name in ("owner", "member", "second")]
        check(admin.post("auth/setup", json=owner | {"setup_key": key}), 201)
        check(member.post("auth/register", json=person), 201)
        account = check(second.post("auth/register", json=other), 201).json()
        browser = play.chromium.launch(args=["--disable-background-networking"])
        errors = []
        try:
            page = login(browser, url, owner)
            page.on("pageerror", lambda e: errors.append(str(e)))
            normal = login(browser, url, person)
            expect(button(normal, TITLE)).to_have_count(0)
            panel = page.get_by_role("dialog", name=TITLE)
            shared_connection(panel, page, peer)
            ref, = refs(member)
            path = BASE + "/" + ref["id"]
            button(panel, "关闭" + TITLE).click()
            access(admin, member, second, account, peer, path, ref)
            button(page, TITLE).click()
            click(panel, "影响预览")
            expect(panel).to_contain_text(SHARED)
            expect(panel).to_contain_text("个人引用 1 个")
            assert PRIVATE not in panel.inner_text()
            page.screenshot(path=HERE / "workspace-impact.png")
            prompts = []
            def accept(dialog):
                prompts.append(dialog.message)
                dialog.accept()
            page.on("dialog", accept)
            click(panel, "停用")
            expect(panel).to_contain_text("此版本已阻止新调用")
            assert SHARED in prompts[0] and "原号核实" in prompts[0] and PRIVATE not in prompts[0]
            button(panel, "影响预览").scroll_into_view_if_needed()
            page.screenshot(path=HERE / "workspace-disabled.png")
            assert ref not in refs(member) and ref not in refs(admin, DEFS)
            bind(member, ref, "停用旧引用", "agents", 409)
            assert get(member, path + "/versions/1")["disabled"]
            assert not get(member, BASE + "?status=published")["items"]
            assert not calls(peer) and not errors
            record("G09-disabled", prompt=prompts[0], cached_binding=409, calls=0,
                   chromium=browser.version, postgres=db.info.server_version, page_errors=errors)
        finally:
            browser.close()


if __name__ == "__main__":
    run()
