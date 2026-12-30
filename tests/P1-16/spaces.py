"""Check workspace IDs and cross-account denial in two browser contexts."""

import sys

from playwright.sync_api import expect, sync_playwright

from auth import credentials
from lab import OUT, environment
from onsite import button, fill, screenshot


def ids(user):
    return {item["kind"]: item["workspace_id"] for item in user["workspaces"]}


def sign_in(browser, url, action, key=None):
    page = browser.new_page()
    page.set_default_timeout(10000)
    page.goto(url)
    if key:
        page.get_by_test_id("setup_key").fill(key)
    else:
        button(page, "注册新账号").click()
    fill(page, credentials(action))
    with page.expect_response(f"**/api/v1/auth/{action}") as response:
        page.get_by_test_id("submit").click()
    assert response.value.status == 201
    user = response.value.json()
    spaces = ids(user)
    assert set(spaces) == {"public", "personal"}
    assert user["workspace_id"] == spaces["public"]
    button(page, "切换工作空间").click()
    for kind, wid in spaces.items():
        entry = page.get_by_test_id("space-" + kind)
        expect(entry.locator(".space-id")).to_have_text("#" + wid)
        expect(entry).to_have_attribute("aria-pressed", str(kind == "public").lower())
    expect(page.get_by_test_id("active-workspace")).to_have_text("公共空间#" + spaces["public"])
    button(page, "关闭空间选择").click()
    return page, user


def compare(page, url, user, other, directory, emit):
    spaces, peer = ids(user), ids(other)
    page.get_by_role("button", name="切换工作空间", exact=True).click()
    page.get_by_test_id("space-personal").click()
    heading = page.get_by_test_id("active-workspace")
    expect(heading).to_have_text("个人空间#" + spaces["personal"])
    page.reload()
    expect(heading).to_have_text("个人空间#" + spaces["personal"])
    expect(page.get_by_text("只有你能进入这个个人空间。")).to_be_visible()
    screenshot(page, directory, user["role"] + "-personal")
    page.goto(url + "/spaces.html")
    pair = spaces["public"] + "/" + spaces["personal"]
    expect(page.locator("#pair")).to_have_text(pair)
    field = page.get_by_label("输入另一个窗口的编号组合")
    submit = button(page, "核对编号并尝试切换")
    output = page.locator("output")
    field.fill(pair)
    submit.click()
    expect(output).to_contain_text("未尝试切换")
    field.fill(spaces["personal"] + "/" + peer["personal"])
    submit.click()
    expect(output).to_contain_text("公共空间编号不同")
    field.fill(peer["public"] + "/" + peer["personal"])
    with page.expect_response("**/api/v1/auth/workspace") as denied:
        submit.click()
    response = denied.value
    assert response.request.post_data_json == {"workspace_id": peer["personal"]}
    assert response.status == 403 and response.json()["error"]["code"] == "forbidden"
    expect(output).to_contain_text("服务器拒绝切换（403）")
    expect(output).to_contain_text("仍为 #" + spaces["personal"])
    screenshot(page, directory, user["role"] + "-denied")
    current = page.request.get(url + "/api/v1/auth/me").json()
    assert current["principal_id"] == user["principal_id"] and ids(current) == spaces
    assert current["workspace_id"] == spaces["personal"]
    emit("denied", role=user["role"], public=spaces["public"], personal=spaces["personal"],
         target=peer["personal"], status=response.status, code="forbidden",
         request_id=response.headers["x-request-id"], unchanged=True)


def verify(name):
    directory = OUT / name
    directory.mkdir(parents=True)
    with environment(name, workspace_review=True) as (url, _, key, emit), sync_playwright() as pw:
        browser = pw.chromium.launch()
        owner, a = sign_in(browser, url, "setup", key)
        member, b = sign_in(browser, url, "register")
        assert a["org_id"] == b["org_id"] and a["principal_id"] != b["principal_id"]
        assert ids(a)["public"] == ids(b)["public"]
        assert ids(a)["personal"] != ids(b)["personal"]
        for page, user in ((owner, a), (member, b)):
            expect(page.get_by_text("所有成员共用这个空间，每个人的对话仅自己可见。")).to_be_visible()
            screenshot(page, directory, user["role"] + "-public")
        compare(owner, url, a, b, directory, emit)
        compare(member, url, b, a, directory, emit)
        browser.close()


if __name__ == "__main__":
    verify(sys.argv[1])
