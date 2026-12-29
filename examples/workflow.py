"""Python 3.10+ • AET_BASE includes the proxy prefix. AET_TOKEN is a personal key."""

import json
import os
import sys
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

BASE = os.environ["AET_BASE"].rstrip("/") + "/api/v1/"
HEADERS = {
    "Authorization": "Bearer " + os.environ["AET_TOKEN"],
    "X-Requested-With": "aet-web",
}
LINK = (
    "root_id",
    "revision_no",
    "task_id",
    "attempt_no",
    "question_id",
    "wait_version",
)


class LocalOnly(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def call(path, body=None, key=None, after=None):
    headers = HEADERS.copy()
    if key:
        headers["Idempotency-Key"] = key
    if after is not None:
        headers["Last-Event-ID"] = after
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    with build_opener(LocalOnly).open(
        Request(BASE + path, data, headers), timeout=20
    ) as response:
        if after is not None:
            for line in response:
                if line.startswith(b"data: "):
                    event = json.loads(line[6:])
                    if event.get("previous") != after:
                        raise SystemExit(event.get("code", "cursor_invalid"))
                    return event
            raise SystemExit("no event")
        if response.headers.get_content_type() == "text/plain":
            return response.read().decode()
        return json.load(response)


def run(action, root, *args):
    if action == "submit":
        version, key, message = args
        target = {"mode": "supervisor", "resource_id": root, "version": int(version)}
        preview = call("chat/preview", target)
        return call(
            "tasks",
            dict(
                **target,
                command="submit",
                message=message,
                fingerprint=preview["fingerprint"],
            ),
            key,
        )
    path = "tasks/" + root
    if action == "next":
        return call(path + "/stream", after=args[0])
    view = call(path)
    if action == "reply":
        question, key, answer = args
        q = next(q for q in view["questions"] if q["question_id"] == question)
        body = {field: q[field] for field in LINK}
        return call(
            path + "/replies", dict(**body, command="reply", answer=answer), key
        )
    if action != "read":
        raise SystemExit("submit | next | read | reply")
    nodes = call(path + "/graph")["nodes"]
    pin = view["final_result_ref"]
    text = (
        call("tasks/{root_id}/results/{ref}/{version}/content".format(**pin))
        if pin
        else None
    )
    return {
        "snapshot": view,
        "children": [n for n in nodes if n["parent_id"] and n["root_id"] == root],
        "result": text,
    }


if __name__ == "__main__":
    try:
        print(json.dumps(run(*sys.argv[1:]), ensure_ascii=False))
    except HTTPError as error:
        raise SystemExit(
            f"HTTP {error.code} {error.headers.get('X-Request-ID', '')}"
        ) from None
