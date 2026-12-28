"""Two independent outbound tasks on one connection, with the first waiting."""
import json
import logging
import os
from unittest.mock import patch

from live_supervisor import DAY, Remote, connect, emit, members, peer, pick, request, schedule, submit, write
from entries import execute, lab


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
        write(user, "tasks/"+a["root_id"]+"/replies", reply)
        schedule(state,a["root_id"],"done",external=True)
        assert request(user,"tasks/"+a["root_id"])["state"]=="done"
        assert request(user,"tasks/"+b["root_id"])["answer"] == done["answer"]
        assert [m["method"] for m in first.log] == ["send","get","send"]
        assert len(second.log)==1 and not state.model.book
        emit("A2A-directed", first=a["root_id"], second=b["root_id"], question=q["question_id"],
             first_requests=first.log, second_requests=second.log, second_after_reply=0)


if __name__ == "__main__":
    logging.disable(logging.INFO)
    main()
