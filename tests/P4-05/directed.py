"""Two independent outbound tasks on one connection, with the first waiting."""
import json
import logging
import os
import sys
from pathlib import Path
from unittest.mock import patch

from live_supervisor import DAY, Remote, connect, emit, members, peer, pick, request, schedule, submit, write
from entries import execute, lab


def browser_reply(state, reply):
    from query_ui import click, session, sync_playwright

    out = Path(__file__).parent / ".runtime/directed"
    out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as play, play.chromium.launch() as browser:
        page = session(state, browser, state.user)
        click(page, "待补充信息")
        inbox = page.get_by_role("dialog", name="待补充信息")
        item = inbox.get_by_text("请确认乙仓区域")
        item.wait_for()
        page.screenshot(path=out / "pending.png")
        item.click()
        form = page.get_by_test_id("reply-form")
        form.get_by_label("请确认乙仓区域").fill(reply["answer"])
        page.screenshot(path=out / "reply.png")
        with page.expect_response(f"**/tasks/{reply['root_id']}/replies") as sent:
            click(form, "提交回复")
        assert sent.value.status == 200 and sent.value.request.post_data_json == reply
        emit("A2A-reply", chromium=browser.version, **reply, status=sent.value.status)


def main():
    with peer() as service, members() as state, patch.dict(
        os.environ, AET_MCP_ENDPOINTS=service.card_url + "," + service.endpoint
    ):
        lab.dual.slot(state.admin)
        user = state.user
        ref, _, _ = connect(state.owner, service)
        target = pick(user, ref, "mention")
        message = json.dumps({"date": DAY})
        first, second = Remote("C"), Remote("second")
        first.ids = dict(taskId="case-A", contextId="context-A")
        second.ids = dict(taskId="case-B", contextId="context-B")
        service.respond = first
        _, a = submit(user, target, message)
        execute(state, a, "waiting")
        q, = request(user, "questions")["questions"]
        assert q["root_id"] == a["root_id"]
        service.respond = second
        _, b = submit(user, target, message)
        execute(state, b)
        done = request(user,"tasks/"+b["root_id"])
        assert done["state"] == "done" and len(second.log)==1
        service.respond = first
        reply = {k:q[k] for k in ("root_id","task_id","attempt_no","revision_no","question_id","wait_version")}
        reply.update(command="reply",answer="北区")
        path = "tasks/" + a["root_id"] + "/replies"
        if "--browser" in sys.argv:
            browser_reply(state, reply)
        else:
            write(user, path, reply)
        write(user, path, reply, 409)
        schedule(state,a["root_id"],"done",external=True)
        assert request(user,"tasks/"+a["root_id"])["state"]=="done"
        assert request(user,"tasks/"+b["root_id"])["answer"] == done["answer"]
        assert [m["method"] for m in first.log] == ["send","get","send"]
        assert first.log[1]["path"].endswith("/case-A")
        assert first.log[2]["task"] == "case-A" and first.log[2]["context"] == "context-A"
        assert len(second.log)==1 and not state.model.book
        emit("A2A-directed", first=a["root_id"], second=b["root_id"], question=q["question_id"],
             first_requests=first.log, second_requests=second.log, second_after_reply=0,
             replay=409, second_answer_unchanged=True, model_calls=0)


if __name__ == "__main__":
    logging.disable(logging.INFO)
    main()
