import asyncio
import base64
import time
from io import BytesIO

import pytest
from PIL import Image

from app.connectors import security
from app.connectors.a2a import outbound
from a2a_wire_peer import peer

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


@pytest.mark.parametrize("binding", BINDINGS)
@pytest.mark.parametrize("bad", [
    {"artifactUpdate": {**delta("a", "9")["artifactUpdate"], "contextId": "wrong"}},
    {"statusUpdate": {**status("COMPLETED")["statusUpdate"], "taskId": "unrelated"}},
    {"message": message("wrong")},
    {"task": task("COMPLETED")},
    delta("not-started", "9", append=True),
    delta("a", "9", last=False),
    {"artifactUpdate": {**IDS, "artifact": {"artifactId": "a", "parts": [{"url": "https://other.invalid"}]}}},
    {"statusUpdate": {**IDS, "status": {"state": "TASK_STATE_WORKING", "message": {
        **message("progress"), "contextId": "unrelated"}}}},
    {"statusUpdate": {**IDS, "status": {"state": "TASK_STATE_UNKNOWN"}}},
])
def test_invalid_stream_never_delivers_partial_outputs(agent, binding, bad):
    report = bind(agent, binding, [[{"task": task("WORKING")}, bad, status("COMPLETED")]])
    with pytest.raises(outbound.WireError) as error:
        run(outbound.send(report, agent.token, **INPUT, stream=True))
    assert error.value.submitted
    assert error.value.result.state == "working"
    assert not error.value.result.text and not error.value.result.attachments
    check_calls(agent, binding, [STREAM])


@pytest.mark.parametrize("state", ["FAILED", "CANCELED", "REJECTED", "AUTH_REQUIRED"])
def test_failure_states_never_publish_partial_artifacts(agent, state):
    report = bind(agent, "HTTP+JSON", [frames()[:-1] + [status(state)]])
    result = run(outbound.send(report, agent.token, **INPUT, stream=True))
    assert result.state == state.lower()
    assert not result.text and not result.attachments


@pytest.mark.parametrize("binding", BINDINGS)
def test_missing_credentials_or_last_moment_revocation_deny_delivery(agent, binding):
    report = bind(agent, binding, [])
    with pytest.raises(outbound.WireError, match="a2a_credential"):
        run(outbound.send(report, None, **INPUT))
    for call, args in ((outbound.send, INPUT), (outbound.cancel, TASK)):
        with pytest.raises(outbound.WireError, match="a2a_denied") as error:
            run(call(report, agent.token, **args, authorize=lambda: False))
        assert not error.value.submitted
    assert len(agent.calls) == 1


def test_rpc_response_ids_must_match(agent):
    report = bind(agent, "JSONRPC", [])
    agent.respond = lambda *_: {"jsonrpc": "2.0", "id": "other", "result": {"task": task("COMPLETED")}}
    with pytest.raises(outbound.WireError, match="a2a_rpc") as error:
        run(outbound.send(report, agent.token, **INPUT))
    assert error.value.submitted
    check_calls(agent, "JSONRPC", [SEND])


def test_timeout_does_not_retry(agent):
    def slow(*_):
        time.sleep(0.5)
        return {"message": message("too late")}

    report = bind(agent, "HTTP+JSON", [])
    agent.respond = slow
    with pytest.raises(outbound.WireError) as error:
        run(outbound.send(report, agent.token, timeout=0.2, **INPUT))
    assert error.value.submitted and error.value.result is None
    check_calls(agent, "HTTP+JSON", [SEND])


def test_secret_cannot_be_echoed_across_artifacts(agent):
    report = bind(agent, "HTTP+JSON", [[{"task": task("WORKING")},
                                        delta("a", agent.token[:9], last=False),
                                        delta("a", agent.token[9:], append=True), status("COMPLETED")]])
    with pytest.raises(outbound.WireError) as error:
        run(outbound.send(report, agent.token, **INPUT, stream=True))
    assert agent.token not in str(error.value)
    assert error.value.result.state == "working" and not error.value.result.text


def png(width, height):
    output = BytesIO()
    with Image.new("1", (width, height)) as image:
        image.save(output, format="PNG")
    return output.getvalue()


def file_stream(agent, part, raw):
    def fragment(chunk, last):
        artifact = {"artifactId": "file", "parts": [{**part, "raw": base64.b64encode(chunk).decode()}]}
        return {"artifactUpdate": {**IDS, "artifact": artifact, "append": last, "lastChunk": last}}

    return bind(agent, "HTTP+JSON", [[{"task": task("WORKING")},
                                       fragment(raw[:17], False), delta("summary", "乙仓"),
                                       fragment(raw[17:], True), status("COMPLETED")]])


@pytest.mark.parametrize("mime,name,content", [
    ("text/plain", "inventory.txt", lambda: b"a" * 1024**2),
    ("image/png", "inventory.png", lambda: png(5000, 5000)),
])
def test_http_exact_attachment_limits_and_interleaved_bytes(agent, mime, name, content):
    raw = content()
    attachment = outbound.Attachment(name, mime, raw)
    part = {"filename": name, "mediaType": mime}
    report = file_stream(agent, part, raw)
    result = run(outbound.send(report, agent.token, **INPUT, attachments=(attachment,), stream=True))
    assert result.attachments == (attachment,) and result.text == "乙仓"
    sent, = check_calls(agent, "HTTP+JSON", [STREAM])
    assert sent["message"]["parts"][-1] == {**part, "raw": base64.b64encode(raw).decode()}


@pytest.mark.parametrize("mime,name,content", [
    ("text/plain", "inventory.txt", lambda: b"a" * (1024**2 + 1)),
    ("image/png", "inventory.png", lambda: png(5001, 5000)),
])
def test_http_rejects_oversized_streamed_file_and_summary(agent, mime, name, content):
    report = file_stream(agent, {"filename": name, "mediaType": mime}, content())
    with pytest.raises(outbound.WireError, match="a2a_attachment") as error:
        run(outbound.send(report, agent.token, **INPUT, stream=True))
    assert error.value.submitted
    assert not error.value.result.text and not error.value.result.attachments
    check_calls(agent, "HTTP+JSON", [STREAM])


@pytest.mark.parametrize("mime,raw", [
    ("text/plain", lambda: b"a" * (1024**2 + 1)),
    ("text/plain", lambda: b"\xff"),
    ("image/png", lambda: png(5001, 5000)),
    ("image/png", lambda: b"fake"),
    ("image/jpeg", lambda: png(4, 4)),
    ("application/pdf", lambda: b"%PDF"),
])
def test_http_rejects_invalid_attachments_without_silent_text_fallback(agent, mime, raw):
    agent.card["defaultInputModes"].append("image/jpeg")
    report = bind(agent, "HTTP+JSON", [])
    with pytest.raises(outbound.WireError, match="a2a_attachment") as error:
        run(outbound.send(report, agent.token, **INPUT, attachments=(outbound.Attachment("a", mime, raw()),)))
    assert not error.value.submitted and len(agent.calls) == 1


def test_json_rpc_only_accepts_text_both_ways(agent):
    report = bind(agent, "JSONRPC", [{"message": {**message(""), "parts": [
        {"mediaType": "text/plain", "filename": "a.txt", "raw": "YQ=="}]}}])
    with pytest.raises(outbound.WireError, match="a2a_attachment"):
        run(outbound.send(report, agent.token, **INPUT, attachments=(outbound.Attachment("a.txt", "text/plain", b"a"),)))
    with pytest.raises(outbound.WireError, match="a2a_parts"):
        run(outbound.send(report, agent.token, **INPUT))
    sent, = check_calls(agent, "JSONRPC", [SEND])
    assert sent["configuration"]["acceptedOutputModes"] == ["text/plain"]


@pytest.mark.parametrize("conflict", [False, True])
def test_stream_event_ids_deduplicate_only_exact_replays(agent, conflict):
    stream = [{"task": task("WORKING")}, delta("a", "乙", last=False), delta("a", "仓", True, False),
              delta("a", "错" if conflict else "仓", True, False), delta("a", "9", True), status("COMPLETED")]
    agent.event_ids = {2: "part2", 3: "part2"}
    report = bind(agent, "HTTP+JSON", [stream])
    request = outbound.send(report, agent.token, **INPUT, stream=True)
    if conflict:
        with pytest.raises(outbound.WireError, match="a2a_conflict"):
            run(request)
    else:
        assert run(request).text == "乙仓9"
    check_calls(agent, "HTTP+JSON", [STREAM])


@pytest.mark.parametrize("invalid", [
    {"id": "another"},
    {"contextId": "another"},
    {"status": {"state": "TASK_STATE_INPUT_REQUIRED"}},
])
def test_reply_preflight_does_not_submit_on_invalid_question(agent, invalid):
    report = bind(agent, "JSONRPC", [task("INPUT_REQUIRED", "日期？") | invalid])
    with pytest.raises(outbound.WireError) as error:
        run(outbound.send(report, agent.token, **TASK, **INPUT, question_id="m-1"))
    assert not error.value.submitted
    check_calls(agent, "JSONRPC", [GET])


def test_unapproved_service_on_same_host_is_never_contacted(agent):
    agent.card["supportedInterfaces"][0]["url"] += "/different"
    with pytest.raises(outbound.WireError, match="a2a_destination"):
        run(outbound.discover(agent.card_url))
    assert len(agent.calls) == 1
