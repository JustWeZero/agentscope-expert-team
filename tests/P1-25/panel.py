"""Authenticated Chromium helpers for a configured space model provider."""

from playwright.sync_api import expect


def button(view, name):
    return view.get_by_role("button", name=name, exact=True)


def center(page):
    if not button(page, "空间模型").is_visible():
        page.locator("aside summary", has_text="空间管理").click()
    with page.expect_response("**/api/v1/space-models") as result:
        button(page, "空间模型").click()
    assert result.value.status == 200
    return page.get_by_role("dialog", name="空间模型", exact=True)


def action(page, panel, label, name, status=200, timeout=15000):
    with page.expect_response(
        "**/api/v1/space-models/*/" + name, timeout=timeout
    ) as result:
        button(panel, label).click()
    assert result.value.status == status, (name, result.value.status)
    return result.value.json()


def publish(page, model, key, *, provider="local-vllm"):
    panel = center(page)
    button(panel, "导入模型").click()
    form = page.get_by_role("dialog", name="导入空间模型", exact=True)
    form.get_by_label("供应商").select_option(provider)
    form.get_by_label("模型 ID", exact=True).fill(model)
    form.get_by_label("调用协议").select_option("chat")
    form.get_by_label("流式输出", exact=True).check()
    form.get_by_label("上下文窗口（Token）", exact=True).fill("2048")
    form.get_by_label("最大输出（Token）", exact=True).fill("384")
    form.get_by_label("温度", exact=True).fill("0")
    try:
        form.get_by_label("访问密钥", exact=True).fill(key)
    except Exception:
        raise AssertionError("无法填写空间模型访问密钥") from None
    with page.expect_response("**/api/v1/space-models") as result:
        button(form, "保存草稿").click()
    assert result.value.status == 201
    draft = result.value.json()
    rows = panel.get_by_role("listitem").filter(has=page.get_by_text(model, exact=True))
    row = rows.filter(has_text=f"第 {draft['version']} 版")
    checked = action(page, row, "验证模型", "verify", timeout=165000)
    assert checked["status"] == "verified", checked["status"]
    published = action(page, row, "发布模型", "publish")
    assert published["status"] == "published"
    expect(row).to_contain_text("已发布")
    button(panel, "关闭窗口").click()
    return published


def bind(page):
    panel = center(page)
    first = (
        panel.get_by_role("listitem")
        .filter(has=page.get_by_text("已发布", exact=True))
        .first
    )
    with page.expect_response("**/api/v1/conversations") as catalog:
        binding = action(page, first, "绑定测试专家", "bind")
    assert catalog.value.status == 200
    assert any(
        row["resource_id"] == binding["resource_id"]
        and row["version"] == binding["version"]
        for row in catalog.value.json()["experts"]
    )
    expect(panel.get_by_role("status")).to_contain_text("已为你绑定测试专家")
    button(panel, "关闭窗口").click()
    if not page.get_by_test_id("dialogue").count():
        expect(page.get_by_label("选择预置专家", exact=True)).to_have_value(
            binding["resource_id"]
        )
    return binding


def disable(page, version, output):
    panel = center(page)
    row = panel.get_by_role("listitem").filter(has_text=f"第 {version} 版")
    with page.expect_response("**/api/v1/space-models/*/impact") as result:
        button(row, "查看停用影响").click()
    assert result.value.status == 200
    info = result.value.json()
    assert info == {"references": 2, "pending": 1}
    expect(row).to_contain_text("涉及 2 个成员引用和 1 个未结束的任务")
    expect(row.get_by_test_id("model-impact").get_by_text("取消")).to_be_focused()
    expect(button(row, "确认停用")).to_be_in_viewport(ratio=0.95)
    output.mkdir(parents=True, exist_ok=True)
    panel.screenshot(path=output / "impact.png")
    assert action(page, row, "确认停用", "disable")["status"] == "disabled"
    expect(row.get_by_text("已停用", exact=True)).to_be_visible()
