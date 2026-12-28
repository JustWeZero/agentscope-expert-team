"""Isolated warehouse comparisons through the live supervisor, task API and leased runners."""
import base64
import json
import os
import sys
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "e2e/external")]
from wire.a2a_wire_peer import peer
from mixed import (DAY, business, define, emit, graph, live_model, members, pick, publish,
                   publish_model, release, request, schedule, submit, warehouse, write)
from connections import write as command
from warehouses import restart


def connect(user, service, shared=True, binding="HTTP+JSON", stream=True, continue_context=False, files=False):
    base = ("workspace/" if shared else "") + "agent-connections"
    body = dict(protocol="a2a", binding=binding, card_url=service.card_url, name="乙仓远程",
                endpoint=service.endpoint, token=service.token, stream=stream, allow_cancel=True, continue_context=continue_context,
                allow_files=files, capabilities=[dict(tool="stock", fields=["date","files"] if files else ["date"])])
    draft = command(user, base, body, status=201)
    path = base + "/" + draft["id"]
    checked = command(user, path + "/detect", draft=draft)
    assert checked["verified"], checked["problems"]
    release = command(user, path + "/publish", {"name": "乙仓库存"}, draft=checked)
    assert "token" not in str(release)
    options = request(user, "workspace/agent-definitions" if shared else "agents")["options"]
    worker, = [i for i in options["candidates"] if i.get("protocol") == "A2A" and i["ref"]["version"]
               and i["ref"]["origin"] == ("shared" if shared else "personal")]
    return worker["ref"], path, release


class Remote:
    def __init__(self, case):
        self.case = case
        self.count = 0
        self.log = []
        self.ids = dict(taskId="task-" + case, contextId="context-" + case)

    def task(self, state, text=None):
        result = dict(id=self.ids["taskId"], contextId=self.ids["contextId"],
                      status=dict(state="TASK_STATE_" + state))
        if text:
            result["status"]["message"] = dict(**self.ids, messageId="question-" + self.case,
                role="ROLE_AGENT", parts=[{"text": text}])
        return result

    def __call__(self, path, payload):
        data = json.dumps({"conditions": {"日期": DAY}, "数量": 19, "ref": "B-" + self.case}, ensure_ascii=False)
        if path.endswith(":subscribe"):
            self.log.append({"method": "subscribe", "path": path})
            return [{"task": self.task("COMPLETED", data)}]
        if path.endswith(":cancel"):
            self.log.append({"method": "cancel", "path": path})
            return self.task("CANCELED")
        if not payload:
            self.log.append({"method": "get", "path": path})
            return self.task("INPUT_REQUIRED", "请确认乙仓区域") if self.case == "C" else self.task("COMPLETED", data)
        message = payload["message"]
        text = message["parts"][0]["text"]
        files = [p for p in message["parts"] if "raw" in p]
        if self.case == "H":
            assert len(files) == 1 and files[0]["filename"] == "stock.txt"
            assert base64.b64decode(files[0]["raw"]) == b"batch-560"
        else:
            assert not files
        self.count += 1
        self.log.append(dict(method="send", id=message["messageId"], text=text, attachments=[p["filename"] for p in files],
                             task=message.get("taskId"), context=message.get("contextId")))
        if self.count == 1:
            assert json.loads(text) == {"date": DAY} and "taskId" not in message
            if self.case == "C":
                return [{"task": self.task("INPUT_REQUIRED", "请确认乙仓区域")}]
        else:
            assert self.case == "C" and self.count == 2 and text == "北区"
            assert all(message[k] == v for k,v in self.ids.items())
        if self.case == "U":
            return []
        first = {"task": self.task("WORKING")}
        part = dict(artifactId="inventory", parts=[dict(text=data[:12])])
        progress = {"artifactUpdate": dict(**self.ids, artifact=part, lastChunk=False)}
        if self.case == "D":
            return [first, progress]
        return [first, progress, {"artifactUpdate": dict(**self.ids,
                    artifact=dict(artifactId="inventory", parts=[dict(text=data[12:])]), append=True, lastChunk=True)},
                {"statusUpdate": dict(**self.ids, status=dict(state="TASK_STATE_COMPLETED"))}]


def supervisor(state, a, b, c, files=False):
    workers = [a,b] + ([c] if c else [])
    steps = [dict(key="甲仓", candidate=a, allowed_tools=[], output_fields=["数量"]),
             dict(key="乙仓", candidate=b, allowed_tools=["stock"], input_fields=["date"], output_fields=["数量"])]
    if files:
        steps[1]["input_fields"].append("files")
    if c:
        steps.append(dict(key="丙仓", candidate=c, read_only=True, allowed_tools=["stock_agent"],
                          input_fields=["date"], output_fields=["数量"]))
    return define(state.owner, state.model_ref, "库存比较" + ("附件" if files else "三仓" if c else "两仓"), "supervisor",
        candidates=workers, team=dict(common_conditions=["日期"], steps=steps),
        instructions="按用户要比较的仓库选择专家。首次按 policy.steps 顺序同时派出所需专家。第一项 key 甲仓，其余放 additional_steps，"
        "每项复制对应的 candidate。所有步骤 inputs 含字段 日期，值为用户指定的 YYYY-MM-DD。甲仓只填日期，"
        "乙仓和丙仓各另填英文键 date，值等于日期。禁止额外字段。所有专家完成后立即用中文交付，"
        "按仓名列出各仓阿拉伯数字库存，算出最高和最低库存差。禁止重算或重复委派。" + ("乙仓还必须在 inputs 填入 files 字段，值为 stock.txt，禁止给其他仓库。" if files else ""))


def web_submit(page, goal):
    from query_ui import click, expect

    click(page, "选择对话目标")
    picker = page.get_by_role("dialog", name="选择对话目标")
    click(picker, "主管对话")
    picker.locator(".option").filter(has_text="库存比较三仓").click()
    click(picker, "确定")
    page.get_by_label("消息", exact=True).fill(goal)
    with page.expect_response("**/chat/preview") as preview:
        click(page, "发送消息")
    dialog = page.get_by_role("dialog", name="确认发送范围")
    expect(dialog).to_contain_text("A2A 1.0 HTTP+JSON")
    expect(dialog).to_contain_text("stock_agent")
    dialog.screenshot(path=HERE / ".runtime/approval.png")
    dialog.locator(".scope").evaluate("el => el.scrollTop = el.scrollHeight")
    dialog.screenshot(path=HERE / ".runtime/authorized.png")
    with page.expect_response(lambda r: r.url.endswith("/tasks") and r.request.method=="POST") as sent:
        click(dialog, "确认发送")
    return preview.value.json(), sent.value.json()


def exercise(state, service, mcp, case, sup, page=None):
    remote = Remote(case)
    service.respond = remote
    user = state.user
    before = len(business(mcp))
    start = perf_counter()
    goal = DAY + (" 比较甲仓、乙仓和丙仓" if case=="B" else " 比较甲仓和乙仓") + "的库存，列出数量和最大差值。"
    if page:
        plan, receipt = web_submit(page, goal)
        assert service.token not in str(plan) and remote.count == 0 and before == len(business(mcp))
    elif case=="T":
        user = state.owner
        plan = request(user, "trials/plan", dict(agent_id=sup["id"], revision=2, mode="live", message=goal), 201)
        receipt = write(user,"trials",dict(plan_id=plan["plan_id"],message=goal),201)
    else:
        target = pick(user, sup)
        kwargs = {}
        if case == "H":
            selection = {k:target[k] for k in ("resource_id","version")}
            items = []
            for name, text in [("stock.txt", b"batch-560"), ("other.txt", b"private-682")]:
                item = write(user,"chat/attachments", dict(**selection, name=name, mime="text/plain",
                             content=base64.b64encode(text).decode()), 201)
                selection["draft_id"] = item["draft_id"]
                items.append(dict(file_id=item["file_id"],version=item["version"]))
            kwargs = dict(attachments=items, draft_id=selection["draft_id"])
        plan, receipt = submit(user, target, goal, **kwargs)
    root = receipt["root_id"]
    assert any(c.get("protocol") == "A2A" for c in plan["delegated"])
    for _ in range(3):
        schedule(state, root, "waiting")
        if graph(state, root):
            break
    assert len(graph(state, root)) == (3 if case=="B" else 2)
    schedule(state, root, "done")
    schedule(state, root, "waiting" if case=="C" else "tool_unknown" if case=="U" else "done", external=True)
    if case=="C":
        if state.admin.execute("SELECT state FROM task WHERE root_id=%s ORDER BY task_id LIMIT 1",(root,)).fetchone()[0]=="ready":
            schedule(state, root, "waiting")
        with restart(user) as q:
            if not q:
                q, = request(user, "questions")["questions"]
            assert "请确认乙仓区域" in q["text"]
            old = graph(state, root)[0]
            reply = {k:q[k] for k in ("root_id","task_id","attempt_no","revision_no","question_id","wait_version")}
            reply.update(command="reply", answer="北区")
            write(user, "tasks/" + root + "/replies", reply)
            write(user, "tasks/" + root + "/replies", reply, 409)
            schedule(state, root, "done", external=True)
            assert graph(state, root)[0] == old
    if case=="B":
        schedule(state, root, "done", external=True)
    children = graph(state, root)
    op = children[1]["operation_id"]
    trace = state.admin.execute(
        """SELECT o.operation_id,o.observation,e.ordinal,e.message_id::text,e.remote_task,e.remote_context,
                  e.remote_question,e.question_id FROM operation o JOIN a2a_exchange e USING(operation_id)
           WHERE o.operation_id=%s ORDER BY e.ordinal""", (op,)).fetchall()
    emit("A2A-graph", scenario=case, root=root, children=children, operations=trace, peer=remote.log,
         mcp=business(mcp)[before:])
    assert op and remote.count == (2 if case=="C" else 1)
    assert [t[3] for t in trace] == [item["id"] for item in remote.log if item["method"]=="send"]
    assert len(business(mcp))-before == int(case=="B")
    assert all(authorized for _, path, _,authorized in service.calls if path != "/card")
    if case=="U":
        assert trace[0][1]=="unknown" and children[1]["body"] is None
        assert children[0]["state"]=="done"
        request(user, f"tasks/{root}/operations/{op}/verify", {"revision_no":1}, status=409)
        assert remote.count == 1 and graph(state,root) == children
        emit("A2A-unknown", root=root, operation_id=op, sends=remote.count, verify=409)
        return
    if case=="D":
        assert [i["method"] for i in remote.log]==["send","subscribe"]
    assert trace[0][1]=="succeeded" and children[1]["body"].count("B-"+case)==1
    schedule(state, root, "done")
    if case=="T":
        request(user, "tasks/" + root, status=404)
        view = request(user, "trials/" + receipt["id"])["snapshot"]
        assert view["state"]=="done" and "19" in (view["answer"] or ""), view["unmet_requirements"]
        emit("A2A-trial", scenario=case, root=root, answer=view["answer"], formal_access=404)
        return
    view = request(user, "tasks/" + root)
    emit("A2A-delivery", scenario=case, root=root, answer=view["answer"], sources=view["sources"],
         final=view["final_result_ref"], elapsed_ms=round((perf_counter()-start)*1000,2))
    assert view["state"]=="done" and not view["unmet_requirements"]
    assert {int(item["task_id"]) for item in view["sources"]}=={i["task_id"] for i in children}
    assert all(n in view["answer"] for n in ["甲","乙","7","19","12"])
    if case=="B":
        assert "丙" in view["answer"]
    if page:
        from query_ui import expect

        expect(page.get_by_test_id("answer")).to_have_text(view["answer"], timeout=25000)
        page.get_by_test_id("answer").scroll_into_view_if_needed()
        page.get_by_test_id("dialogue").screenshot(path=HERE / ".runtime/delivery.png")


def main():
    model = live_model()
    assert model.provider == "deepseek"
    with (peer() as service, warehouse() as mcp, members() as state, patch.dict(os.environ,
            AET_MODEL_TARGETS=json.dumps([model.target]),
            AET_MCP_ENDPOINTS=",".join([service.card_url,service.endpoint,mcp.url]))):
        publish_model(state, model)
        emit("A2A-model", provider=model.provider, model=model.model)
        b, path, saved = connect(state.owner,service, files=True)
        a = define(state.owner,state.model_ref,"甲仓盘点","native",
                   instructions='甲仓在 2026-12-01 盘点为7件。只输出 {"conditions":{"日期":"2026-12-01"},"数量":7}。')
        pin = publish(state.owner,mcp,name="丙仓库存",shared=True)
        aid,_ = release(state.owner,pin,name="丙仓盘点",workspace=True)
        c = dict(origin="shared",id=aid,version=1)
        two = supervisor(state,a,b,None)
        three = supervisor(state,a,b,c)
        cases = sys.argv[1:] or ["A","B","C","D","H","T","U"]
        if "H" in cases:
            attachment = supervisor(state,a,b,None,files=True)
        if cases == ["--browser"]:
            from query_ui import session, sync_playwright

            with sync_playwright() as play, play.chromium.launch() as browser:
                page = session(state, browser, state.user)
                page.set_viewport_size({"width": 1480, "height": 1600})
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                exercise(state, service, mcp, "B", three, page=page)
                assert not errors
                emit("A2A-browser", chromium=browser.version, errors=errors)
            cases = []
        for case in cases:
            exercise(state,service,mcp,case,attachment if case=="H" else three if case=="B" else two)
        impact = request(state.owner, path+"/versions/1/impact")
        emit("A2A-impact", **impact)
        assert impact["shared"] == 3 + int("H" in cases) and impact["personal"] == 0
        old = pick(state.user,two)
        command(state.owner,path+"/versions/1/disable",draft=saved)
        request(state.user,"chat/preview",old,status=409)
        emit("A2A-disabled", cached=409)
        calls = state.admin.execute("""SELECT task_id,attempt_no,request_id::text,outcome,mode,generation_id IS NOT NULL,provider_ms
                   FROM model_call ORDER BY task_id,attempt_no,request_no""").fetchall()
        assert calls and all(call[3:6] == ("completed","live",True) for call in calls)
        emit("A2A-model-calls", provider=model.provider, requests=calls)


if __name__=="__main__":
    main()
