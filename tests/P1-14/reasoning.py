"""Provider output field separation and split credential protection. No live text in logs."""

import json
import secrets
import sys
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.models.stream import Stream
from contracts.models import Blocked


def frame(delta, end=None, *, document=False):
    choice = {
        "index": 0,
        "finish_reason": end,
        ("message" if document else "delta"): delta,
    }
    return json.dumps({"id": "chatcmpl-1", "model": "test", "choices": [choice]})


def rejected(action, code):
    try:
        action()
    except Blocked as e:
        assert e.code == code
    else:
        raise AssertionError(code)


def run():
    key = secrets.token_hex(20)
    for field in ("reasoning", "reasoning_content"):
        stream = Stream("test", key)
        assert stream.ingest(frame({field: "片段一"})) is None
        assert stream.reasoning_delta == "片段一"
        answer = stream.ingest(frame({field: "片段二", "content": "答案"}))
        assert answer.content[0].text == "答案" and stream.reasoning_delta == "片段二"
        stream.ingest(frame({}, "stop"))
        assert stream.complete().content[0].text == "答案"
        doc = Stream("test", key)
        response = doc.document(
            frame(
                {"role": "assistant", field: "片段", "content": "正文"},
                "stop",
                document=True,
            ).encode()
        )
        assert response.content[0].text == "正文" and doc.reasoning_delta == "片段"
        for ending in ("content", field):
            leak = Stream("test", key)
            leak.ingest(frame({field: key[:20]}))
            assert not leak.reasoning_delta
            rejected(
                partial(leak.ingest, frame({ending: key[20:]})), "sensitive_response"
            )
        reverse = Stream("test", key)
        reverse.ingest(frame({"content": key[20:]}))
        rejected(
            partial(reverse.ingest, frame({field: key[:20]}, "stop")),
            "sensitive_response",
        )
        interleaved = Stream("test", key)
        interleaved.ingest(frame({field: key[:10]}))
        interleaved.ingest(frame({"content": key[20:]}))
        rejected(
            partial(interleaved.ingest, frame({field: key[10:20]})),
            "sensitive_response",
        )
        malformed = Stream("test", key)
        rejected(partial(malformed.ingest, frame({field: 42})), "invalid_stream")
        empty = Stream("test", key)
        empty.ingest(frame({field: "只有片段"}, "stop"))
        rejected(empty.complete, "incomplete")
    both = Stream("test", key)
    both.ingest(frame({"reasoning": "同一片段", "reasoning_content": "同一片段"}))
    assert both.reasoning_delta == "同一片段"
    print(
        json.dumps(
            {
                "case": "PASS",
                "aliases": 2,
                "wire_formats": 2,
                "secret_boundaries": 8,
                "duplicate_alias": True,
            }
        )
    )


if __name__ == "__main__":
    run()
