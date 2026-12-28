import asyncio

import pytest

from app.connectors import security
from app.connectors.a2a import outbound
from peer import peer

run = asyncio.run


@pytest.fixture
def agent(monkeypatch):
    with peer() as service:
        monkeypatch.setenv("AET_MCP_ENDPOINTS", f"{service.card_url},{service.endpoint}")
        yield service


def test_preview_pins_one_interface_without_sending_credentials(agent):
    report = run(outbound.discover(agent.card_url, binding="JSONRPC"))
    assert report["auth"] == "bearer"
    assert report["binding"] == "JSONRPC"
    assert report["protocol_version"] == "1.0"
    assert report["endpoint_fingerprint"] == security.target(agent.endpoint).fingerprint
    assert report["skills"]["stock"]["input_modes"] == ["text/plain", "image/png"]
    assert agent.calls == [("GET", "/card", None, False)]
    agent.card["skills"][0]["description"] += " v2"
    assert report["fingerprint"] != run(outbound.discover(agent.card_url, binding="JSONRPC"))["fingerprint"]


def test_no_redirect_or_credential_after_url_change(agent):
    with pytest.raises(outbound.WireError, match="a2a_destination"):
        run(outbound.discover(agent.card_url, agent.token, expected_card_url=agent.endpoint))
    assert not agent.calls
    agent.redirect = True
    with pytest.raises(outbound.WireError):
        run(outbound.discover(agent.card_url, agent.token))
    assert agent.calls == [("GET", "/card", None, True)]


def test_even_an_approved_destination_must_share_the_origin(agent, monkeypatch):
    with peer() as other:
        agent.card["supportedInterfaces"][0]["url"] = other.endpoint
        monkeypatch.setenv("AET_MCP_ENDPOINTS", f"{agent.card_url},{other.endpoint}")
        with pytest.raises(outbound.WireError, match="a2a_destination"):
            run(outbound.discover(agent.card_url, agent.token))
        assert not other.calls


@pytest.mark.parametrize("invalid", [
    {"defaultInputModes": ["image/png"]},
    {"skills": []},
    {"supportedInterfaces": [{"url": "bad", "protocolBinding": "JSONRPC", "protocolVersion": "0.3"}]},
    {"capabilities": {"extensions": [{"required": True}]}},
    {"securityRequirements": [{"schemes": {"oauth": {}}}]},
])
def test_unsupported_cards_cannot_be_used(agent, invalid):
    agent.card.update(invalid)
    with pytest.raises(outbound.WireError) as error:
        run(outbound.discover(agent.card_url))
    assert not error.value.submitted


TASK = {"task_id": "inventory-1", "context_id": "ctx-1"}
IDS = {"taskId": "inventory-1", "contextId": "ctx-1"}
INPUT = {"text": "查询库存", "skill": "stock", "message_id": "operation-1"}
BINDINGS = ("HTTP+JSON", "JSONRPC")


def message(text):
    return {"role": "ROLE_AGENT", "parts": [{"text": text}], "messageId": "m-1"}


def task(state, text=None):
    status = {"state": "TASK_STATE_" + state}
    if text is not None:
        status["message"] = message(text)
    return {"id": IDS["taskId"], "contextId": IDS["contextId"], "status": status}


def delta(key, text, append=False, last=True):
    return {"artifactUpdate": {**IDS, "artifact": {"artifactId": key, "parts": [{"text": text}]},
                               "append": append, "lastChunk": last}}


def status(state):
    return {"statusUpdate": {**IDS, "status": {"state": "TASK_STATE_" + state}}}


def frames():
    return [{"task": task("WORKING")}, delta("a", "甲", last=False), delta("b", "乙", last=False),
            delta("a", "8", append=True), delta("b", "9", append=True), status("COMPLETED")]


def bind(agent, binding, replies):
    def respond(path, body):
        result = replies.pop(0)
        if binding == "HTTP+JSON":
            return result
        envelope = {"jsonrpc": "2.0", "id": body["id"]}
        if isinstance(result, list):
            return [dict(envelope, result=frame) for frame in result]
        return dict(envelope, result=result)

    agent.respond = respond
    return run(outbound.discover(agent.card_url, binding=binding))


def check_calls(agent, binding, expected):
    requests = agent.calls[1:]
    assert all(call[3] for call in requests)
    if binding == "JSONRPC":
        assert all(method == "POST" and path == "/agent" and body["jsonrpc"] == "2.0"
                   for method, path, body, _ in requests)
        assert [call[2]["method"] for call in requests] == [rpc for _, rpc in expected]
        return [call[2]["params"] for call in requests]
    assert [method + " " + path for method, path, _, _ in requests] == [path for path, _ in expected]
    return [call[2] for call in requests]


SEND = ("POST /agent/message:send", "SendMessage")
GET = ("GET /agent/tasks/inventory-1", "GetTask")
CANCEL = ("POST /agent/tasks/inventory-1:cancel", "CancelTask")
STREAM = ("POST /agent/message:stream", "SendStreamingMessage")
SUBSCRIBE = ("POST /agent/tasks/inventory-1:subscribe", "SubscribeToTask")


@pytest.mark.parametrize("binding", BINDINGS)
def test_immediate_followup_and_cancel(agent, binding):
    report = bind(agent, binding, [{"message": {**message("结果"), "contextId": "ctx-1"}},
                                   {"task": task("SUBMITTED")}, task("WORKING"), task("CANCELED")])
    result = run(outbound.send(report, agent.token, **INPUT))
    assert result.state == "completed" and result.text == "结果" and result.task_id is None
    followup = dict(INPUT, message_id="operation-2", context_id=result.context_id)
    assert run(outbound.send(report, agent.token, **followup)).state == "submitted"
    assert run(outbound.get_task(report, agent.token, **TASK)).state == "working"
    assert run(outbound.cancel(report, agent.token, **TASK)).state == "canceled"
    sent, follow, get, cancel = check_calls(agent, binding, [SEND, SEND, GET, CANCEL])
    assert sent["message"] == {"messageId": "operation-1", "role": "ROLE_USER",
                               "parts": [{"text": "查询库存"}, {"text": "技能 ID：stock"}]}
    assert follow["message"]["contextId"] == "ctx-1" and "taskId" not in follow["message"]
    if binding == "JSONRPC":
        assert get == cancel == {"id": "inventory-1"}


@pytest.mark.parametrize("binding", BINDINGS)
def test_targeted_reply_requires_fresh_question(agent, binding):
    waiting = task("INPUT_REQUIRED", "日期？")
    report = bind(agent, binding, [{"task": waiting}, waiting, waiting, {"task": task("COMPLETED", "98")}])
    question = run(outbound.send(report, agent.token, **INPUT))
    assert (question.state, question.text, question.question_id) == ("input_required", "日期？", "m-1")
    reply = dict(INPUT, **TASK, message_id="operation-2", text="周一")
    with pytest.raises(outbound.WireError, match="a2a_question") as error:
        run(outbound.send(report, agent.token, **reply, question_id="expired"))
    assert not error.value.submitted
    result = run(outbound.send(report, agent.token, **reply, question_id=question.question_id))
    assert result.state == "completed" and result.text == "98"
    answer = check_calls(agent, binding, [SEND, GET, GET, SEND])[-1]["message"]
    assert answer == {**IDS, "messageId": "operation-2", "role": "ROLE_USER", "parts": [{"text": "周一"}]}


@pytest.mark.parametrize("binding", BINDINGS)
def test_broken_stream_then_resubscribe_without_resend(agent, binding):
    report = bind(agent, binding, [frames()[:4], frames()])
    progress = []

    async def record(result):
        progress.append((result.task_id, result.context_id, result.state, result.text))

    with pytest.raises(outbound.WireError, match="a2a_incomplete") as error:
        run(outbound.send(report, agent.token, **INPUT, stream=True, on_update=record))
    assert progress == [("inventory-1", "ctx-1", "working", "")]
    assert error.value.submitted and error.value.result.task_id == "inventory-1"
    result = run(outbound.subscribe(report, agent.token, **TASK, on_update=record))
    assert result.state == "completed" and result.text == "甲8\n乙9"
    assert result.first_frame_ms > 0
    check_calls(agent, binding, [STREAM, SUBSCRIBE])
