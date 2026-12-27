"""Authenticated API and actual streaming connections on disposable PostgreSQL."""

import json
import sys
from uuid import uuid4

from measure import environment
from fixtures import pending, seed


def body(question):
    return {
        k:v for k,v in question.items() if k not in ("recipient_id", "text", "conversation_id")
    } | {"command": "reply", "answer": "第一批"}


def key():
    return {"Idempotency-Key": uuid4().hex}


def request(user, method, path, expected=200, **kw):
    response = user.request(method, path, **kw)
    assert response.status_code == expected, (path,response.status_code,response.text)
    if response.content:
        return response.json()


def event(lines):
    return json.loads(next(line[6:] for line in lines if line.startswith("data: ")))


def submit(user, cid=None):
    payload = dict(command="submit", resource_id="1", version=1, message="恢复测试")
    if cid:
        payload["conversation_id"] = cid
    return request(user, "POST", "tasks", headers=key(), json=payload)


def check(db, user, emit):
    path = "conversations/1"
    initial = request(user, "GET", path)
    first = seed(db, 1)
    q = request(user, "GET", "questions")["questions"]
    assert len(q)==1 and q[0]["question_id"]==first and q[0]["conversation_id"]=="1"
    waiting = request(user, "GET", path)
    assert waiting["questions"][0]["text"] == q[0]["text"] and waiting["state"] == "waiting"
    assert waiting["activity"][-1]["kind"] == "question.waiting"
    action = "tasks/1/replies"
    reply = body(q[0])
    for k in ("revision_no", "attempt_no","wait_version","task_id","question_id","root_id"):
        request(user, "POST", action, 409, headers=key(),
                json=reply | {k: 100 if type(reply[k]) is int else "100"})
    request(user, "POST", action, 422, headers=key(), json=reply | {"command":"tool"})
    with user.stream("GET", path+"/stream", headers={"Last-Event-ID": initial["cursor"]},
                     params={"after":"987"}) as stream:
        assert stream.status_code==200
        lines=stream.iter_lines()
        item=event(lines)
        assert item["kind"]=="question.waiting" and item["previous"]==initial["cursor"]
        headers=key()
        receipt=request(user,"POST",action,headers=headers,json=reply)
        assert request(user,"POST",action,headers=headers,json=reply)==receipt
        request(user,"POST",action,409,headers=headers,json=reply|{"answer":"第二批"})
        request(user,"POST",action,409,headers=key(),json=reply)
        resumed=event(lines)
        assert resumed["kind"]=="question.resumed" and resumed["previous"]==item["event_id"]
        assert not request(user,"GET","questions")["questions"]
        assert db.execute("SELECT count(*) FROM outbox WHERE consumed_at IS NULL").fetchone()==(1,)
        emit("resumed", events=[item,resumed], matching_receipt=True, invalid_replies=9)
        before=pending(db,1)
        detail=request(user,"GET",path)
        assert detail["pending_count"]==1 and detail["verification_ids"]==[before]
        pending(db,1,queryable=False)
        seed(db,1,version=2)
        late=body(request(user,"GET","questions")["questions"][0])
        request(user,"DELETE",path,204)
        reset=event(lines)
        while "code" not in reset:
            reset=event(lines)
        assert reset=={"v":1,"code":"access_lost"} and not any(lines)
    for target in (path,path+"/events",path+"/stream","tasks/1","tasks/1/events","tasks/1/stream",
                   "organizations/1/workspaces/1/tasks/1/snapshot.json",
                   "task-receipts/"+receipt["receipt_id"]):
        request(user,"GET",target,404)
    request(user,"POST",action,404,headers=headers,json=reply)
    request(user,"POST",action,404,headers=key(),json=late)
    request(user,"POST","tasks",404,headers={"Idempotency-Key":"submit18"},
            json=dict(command="submit",resource_id="1",version=1,message="X04 controlled download"))
    assert not request(user,"GET","conversations")["recent"]
    assert not request(user,"GET","questions")["questions"]
    assert db.execute("SELECT count(*),count(query_ref) FROM verification").fetchone()==(2,1)
    for table in ("task","outbox","event","question","operation","intent","root_task","conversation"):
        assert db.execute(f"SELECT count(*) FROM {table}").fetchone()==(0,)
    emit("deleted", before=1, retained=2, active_streams=0, attempts=0)


if __name__ == "__main__":
    with environment(sys.argv[1]) as (_, db, user, _, emit):
        check(db,user,emit)
