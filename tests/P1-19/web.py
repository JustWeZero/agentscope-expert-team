"""X05. Production browser controls, stale administrator and keyboard submission."""

import os
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "P1-16"))
import lab
from auth import credentials
from onsite import button, fill, screenshot
from app.catalog.presets import publish
from app.models.broker import Broker, Connection
from app.storage import Scope

lab.OUT = HERE / ".runtime"


def prepare(db, owner, url, key, staff, member):
    assert owner.post("auth/setup", json=credentials("owner") | {"setup_key": key}).status_code == 201
    invite = owner.post("auth/invitations", json={"email": staff["email"], "role": "admin"})
    assert invite.status_code == 201
    with lab.client(url) as session:
        assert session.post("auth/register", json=staff | {
            "invite_token": invite.json()["invite_token"],
        }).status_code == 201
        assert session.post("auth/register", json=member).status_code == 201

    def scope(email):
        return Scope(*db.execute(
            """SELECT scope_id,org_id,workspace_id,principal_id FROM membership
               JOIN local_account USING(org_id,principal_id) JOIN workspace USING(org_id,workspace_id)
               WHERE kind='public' AND email=%s""", (email,),
        ).fetchone())

    actor = scope("owner@example.test")
    route = Connection(scope(member["email"]), uuid4(), "test", "offline", "deterministic")
    publish(db, actor, Broker("deterministic", [(route, None)]), route)
    db.execute("""
        INSERT INTO queue_policy SELECT org_id,workspace_id,true,10,1,'sandbox'
            FROM workspace WHERE kind='public';
        INSERT INTO executor(holder,token_hash,v,capability,isolation,expires_at,pool_id,slot_id,agent_ready)
            VALUES (gen_random_uuid(),sha256('offline'),1,'direct','sandbox',
                    now()+interval '10 minutes',gen_random_uuid(),gen_random_uuid(),true)
    """)
    return scope(staff["email"]).principal_id


def sign_in(browser, url, person):
    page = browser.new_page()
    page.set_default_timeout(15000)
    page.goto(url)
    fill(page, person)
    with page.expect_response("**/api/v1/settings") as result:
        page.get_by_test_id("submit").click()
    assert result.value.status == 200
    return page


def open_settings(page, preset=False):
    with page.expect_response("**/api/v1/settings") as result:
        group = page.locator("aside summary", has_text="个人偏好")
        if not group.evaluate("el => el.parentElement.open"):
            group.click()
        button(page, "个人设置").click()
    assert result.value.status == 200
    if preset:
        button(page, "平台预置").click()
    return result.value


def editor(page, name, body):
    button(page, "新建提示词").click()
    page.get_by_label("名称", exact=True).fill(name)
    page.get_by_label("提示词内容").fill(body)


def save(page, status):
    with page.expect_response("**/settings/prompts**") as result:
        button(page, "保存提示词").click()
    assert result.value.status == status
    return result.value


def verify(name):
    out = lab.OUT / name
    out.mkdir(parents=True)
    with (
        patch.dict(os.environ, TASK_ADMISSION_OPEN="1"),
        lab.environment(name) as (url, db, key, emit),
        lab.client(url) as owner,
        sync_playwright() as pw,
    ):
        staff, user = credentials("staff"), credentials("member")
        admin_id = prepare(db, owner, url, key, staff, user)
        browser = pw.chromium.launch()
        emit("browser", chromium=browser.version, contexts=2, synthetic_executor=True)
        admin = sign_in(browser, url, staff)
        member = sign_in(browser, url, user)

        open_settings(admin, True)
        editor(admin, "会议纪要", "列出行动项、负责人和截止日期。")
        shared = save(admin, 201).json()
        assert shared["scope"] == "preset"
        expect(button(admin, "编辑会议纪要")).to_be_enabled()
        screenshot(admin, out, "preset")
        button(admin, "关闭窗口").click()

        assert not open_settings(member).json()["manage_presets"]
        with member.expect_response("**/settings") as preference:
            member.get_by_label("发送方式").select_option("ctrl_enter")
        assert preference.value.status == 200 and preference.value.json()["send_mode"] == "ctrl_enter"
        expect(member.get_by_role("status")).to_contain_text("已保存发送方式")
        editor(member, "摘要", "先列要点。")
        own = save(member, 201).json()
        assert own["scope"] == "personal"
        button(member, "编辑摘要").click()
        member.get_by_label("提示词内容").fill("请先列出要点。")
        personal = save(member, 200).json()
        assert personal["body"] == "请先列出要点。" and personal["prompt_id"] == own["prompt_id"]
        expect(button(member, "编辑摘要")).to_be_enabled()
        screenshot(member, out, "personal")
        button(member, "平台预置").click()
        expect(button(member, "编辑会议纪要")).to_have_count(0)
        expect(button(member, "新建提示词")).to_have_count(0)
        endpoint = url + "/api/v1/settings/prompts/" + shared["prompt_id"]
        denied = member.request.patch(endpoint,
            data={"name": "会议纪要", "body": "未经授权的修改"}, headers={"X-Requested-With": "aet-web"})
        assert denied.status == 403 and denied.json()["error"]["code"] == "preset_forbidden"
        emit("member", preset_hidden=True, preset_write=denied.status, personal_updated=True,
             request_id=denied.headers["x-request-id"])
        button(member, "关闭窗口").click()

        response = open_settings(admin, True)
        assert personal["body"] not in response.text()
        button(admin, "编辑会议纪要").click()
        admin.get_by_label("提示词内容").fill("降级后的修改")
        assert db.execute("UPDATE principal SET is_admin=false WHERE principal_id=%s", (admin_id,)).rowcount == 1
        result = save(admin, 403)
        assert result.json()["error"]["code"] == "preset_forbidden"
        expect(admin.get_by_role("alert")).to_contain_text("仅组织管理员")
        expect(button(admin, "编辑会议纪要")).to_have_count(0)
        expect(admin.get_by_role("dialog")).to_contain_text(shared["body"])
        screenshot(admin, out, "demoted")
        button(admin, "将未保存的内容另存为个人提示词").click()
        expect(admin.get_by_label("提示词内容")).to_have_value("降级后的修改")
        admin.get_by_label("名称", exact=True).fill("个人整理")
        saved = save(admin, 201).json()
        assert saved["scope"] == "personal" and saved["body"] == "降级后的修改"
        admin.on("dialog", lambda modal: modal.accept())
        with admin.expect_response("**/settings/prompts/*") as removal:
            button(admin, "删除个人整理").click()
        assert removal.value.status == 204
        expect(admin.get_by_role("dialog")).to_contain_text("暂无个人提示词")
        persisted = db.execute(
            "SELECT body,version FROM prompt_template WHERE prompt_id=%s", (shared["prompt_id"],)
        ).fetchone()
        assert persisted == (shared["body"], 1)
        emit("demotion", stale_editor=result.status, request_id=result.headers["x-request-id"],
             preset_changed=False, personal_create=201, personal_delete=204)

        with member.expect_response("**/settings") as reopened:
            member.reload()
        assert reopened.value.json()["send_mode"] == "ctrl_enter"
        draft = member.get_by_test_id("message")
        draft.fill("整理本周例会")
        for source in ["个人提示词", "平台预置"]:
            button(member, "插入提示词").click()
            button(member, source).click()
            button(member, "插入草稿").click()
        message = "整理本周例会\n" + personal["body"] + "\n" + shared["body"]
        expect(draft).to_have_value(message)
        screenshot(member, out, "compose")
        draft.press("Enter")
        expect(draft).to_have_value(message + "\n")
        assert db.execute("SELECT count(*) FROM task").fetchone() == (0,)
        draft.press("End")
        draft.press("a")
        with member.expect_response("**/api/v1/tasks") as sent:
            draft.press("Control+Enter")
        assert sent.value.status == 200
        assert sent.value.request.post_data_json["message"] == message + "\na"
        expect(member.get_by_test_id("question")).to_have_text(message + "\na")
        counts = db.execute("""SELECT (SELECT count(*) FROM task), (SELECT count(*) FROM model_call),
            (SELECT count(*) FROM management_event WHERE operation='prompt.update' AND outcome='denied')""").fetchone()
        assert counts == (1, 0, 2)
        emit("submission", sources=2, enter_tasks=0, ctrl_enter_tasks=counts[0],
             model_calls=counts[1], denied_updates=counts[2], request_id=sent.value.headers["x-request-id"])
        browser.close()


if __name__ == "__main__":
    verify(sys.argv[1])
