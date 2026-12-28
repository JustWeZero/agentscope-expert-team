"""A2A 1.0 HTTP+JSON and JSON-RPC. The operation ledger owns recovery."""

import base64
from time import perf_counter
from urllib.parse import quote
from uuid import uuid4

from .card import TEXT
from .result import ACTIVE, MEDIA, Assembly, Attachment, Result, identifier
from .transport import WireError, decode, request, site_for

PATHS = {
    "SendMessage": "/message:send",
    "SendStreamingMessage": "/message:stream",
    "GetTask": "/tasks/{}",
    "SubscribeToTask": "/tasks/{}:subscribe",
    "CancelTask": "/tasks/{}:cancel",
}


async def _lines(response):
    # BoundedStream emits through the last newline. httpx2.aiter_lines caps
    # lines at 1 MiB, smaller than a legal base64-encoded attachment.
    async for chunk in response.aiter_raw():
        for line in chunk.splitlines():
            yield line.decode("utf-8")


async def _frames(response, stream, token):
    if not stream:
        yield decode(await response.aread(), token)
        return
    lines, seen, event = [], {}, ""
    async for line in _lines(response):
        if not line:
            if lines:
                raw = "\n".join(lines)
                if event and event in seen:
                    if raw != seen[event]:
                        raise WireError("a2a_conflict")
                else:
                    if event:
                        seen[event] = raw
                    yield decode(raw, token)
            lines, event = [], ""
        elif line.startswith("data:"):
            lines.append(line[5:].removeprefix(" "))
        elif line.startswith("id:"):
            event = line[3:].removeprefix(" ")


async def _call(report, token, method, *, task_id, context_id, on_update, timeout, authorize=None,
                payload=None, modes=None) -> Result:
    rpc = report["binding"] == "JSONRPC"
    stream = method in ("SendStreamingMessage", "SubscribeToTask")
    if (report["protocol_version"] != "1.0" or report["binding"] not in ("HTTP+JSON", "JSONRPC")
            or (stream and not report["streaming"])):
        raise WireError("a2a_interface")
    site = site_for(report["endpoint"])
    if site.fingerprint != report["endpoint_fingerprint"]:
        raise WireError("a2a_destination")
    if report["auth"] == "bearer" and not token:
        raise WireError("a2a_credential")
    if task_id is not None or payload is None:
        identifier(task_id)
        identifier(context_id)
    elif context_id is not None:
        identifier(context_id)
    if modes is None:
        modes = {mode for skill in report["skills"].values() for mode in skill["output_modes"]}
    assembly = Assembly(task_id, context_id, set() if rpc else set(modes), token)
    if rpc:
        request_id = uuid4().hex
        body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": payload or {"id": task_id}}
        suffix = ""
    else:
        suffix = PATHS[method].format(quote(task_id or "", safe=""))
        body = None if method == "GetTask" else payload or {}
    start = perf_counter()
    try:
        async with request(site, token, timeout=timeout, suffix=suffix, body=body,
                           stream=stream, authorize=authorize) as response:
            async for frame in _frames(response, stream, token):
                if assembly.first_frame_ms is None:
                    assembly.first_frame_ms = round((perf_counter() - start) * 1000, 3)
                if rpc:
                    if (frame.get("jsonrpc") != "2.0" or frame.get("id") != request_id
                            or "error" in frame or "result" not in frame):
                        raise WireError("a2a_rpc")
                    frame = frame["result"]
                try:
                    if not stream and payload is not None and not frame.keys() & {"message", "task"}:
                        raise WireError("a2a_response")
                    if method == "SubscribeToTask" and not assembly.current and "task" not in frame:
                        raise WireError("a2a_response")
                    result = assembly.accept(frame, direct=method in ("GetTask", "CancelTask"))
                except (KeyError, ValueError, TypeError, AttributeError):
                    raise WireError("a2a_response") from None
                if result is None:
                    continue
                if on_update:
                    await on_update(result)
                if not stream or result.state not in ACTIVE:
                    return result
            raise WireError("a2a_incomplete")
    except WireError as error:
        if method in ("GetTask", "SubscribeToTask"):
            error.submitted = False
        error.result = assembly.current
        raise


async def send(report, token, *, skill: str, text: str, message_id: str, task_id=None, context_id=None,
               question_id=None, attachments: tuple[Attachment, ...] = (), stream=False, on_update=None,
               authorize=None, timeout=30) -> Result:
    selected = report["skills"].get(skill)
    if not selected or not text.strip() or len(text) > 32000 or "\0" in text or (token and token in text):
        raise WireError("a2a_input")
    rpc = report["binding"] == "JSONRPC"
    modes = [mode for mode in selected["output_modes"] if mode in (TEXT if rpc else MEDIA)]
    parts = [{"text": text}]
    message = {"messageId": identifier(message_id), "role": "ROLE_USER", "parts": parts}
    if context_id is not None:
        message["contextId"] = identifier(context_id)
    if task_id is not None:
        message["taskId"] = identifier(task_id)
        identifier(question_id)
    elif question_id is not None:
        raise WireError("a2a_question")
    else:
        parts.append({"text": "技能 ID：" + skill})
    for file in attachments:
        if rpc:
            raise WireError("a2a_attachment")
        file.validate(selected["input_modes"], token)
        parts.append({"mediaType": file.media_type, "filename": file.name,
                      "raw": base64.b64encode(file.content).decode("ascii")})
    if task_id is not None:
        current = await get_task(report, token, task_id=task_id, context_id=context_id, timeout=timeout)
        if current.state != "input_required" or current.question_id != question_id:
            raise WireError("a2a_question")
    payload = {"message": message, "configuration": {
        "acceptedOutputModes": modes, "historyLength": 0, "returnImmediately": True,
    }}
    return await _call(report, token, "SendStreamingMessage" if stream else "SendMessage",
                       task_id=task_id, context_id=context_id, on_update=on_update, timeout=timeout,
                       authorize=authorize, payload=payload, modes=modes)


async def get_task(report, token, *, task_id, context_id, on_update=None, timeout=30) -> Result:
    return await _call(report, token, "GetTask", task_id=task_id, context_id=context_id,
                       on_update=on_update, timeout=timeout)


async def subscribe(report, token, *, task_id, context_id, on_update=None, timeout=30) -> Result:
    return await _call(report, token, "SubscribeToTask", task_id=task_id, context_id=context_id,
                       on_update=on_update, timeout=timeout)


async def cancel(report, token, *, task_id, context_id, on_update=None, authorize=None, timeout=30) -> Result:
    return await _call(report, token, "CancelTask", task_id=task_id, context_id=context_id,
                       on_update=on_update, authorize=authorize, timeout=timeout)
