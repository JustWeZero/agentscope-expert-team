"""Count actual HTTP requests on an isolated port. Keep keys and prompts out of evidence."""

import json
import secrets
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import uuid4


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        try:
            self.reply()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def reply(self):
        s = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if getattr(s, "capture_turn", False):
            s.last_messages = body["messages"]
            s.effort = body.get("reasoning_effort")
        scenario = s.scenario
        uid = str(uuid4())
        auth = self.headers.get("Authorization") == "Bearer " + s.secret
        stream = body.get("stream")
        s.book.append(
            {
                "path": self.path,
                "model": body["model"],
                "stream": stream,
                "fields": sorted(body),
                "thinking": body.get("thinking"),
                "authorized": auth,
                "scenario": scenario,
                "gateway": self.headers.get("X-Client-Request-Id"),
                "provider": uid,
            }
        )
        if not auth or (scenario == "strict" and "stream_options" in body):
            self.send_response(400)
            self.send_header("X-Request-ID", uid)
            self.end_headers()
            self.wfile.write(s.secret.encode())
            return
        self.send_response(200)
        as_json = not stream or scenario == "json"
        self.send_header(
            "Content-Type", "application/json" if as_json else "text/event-stream"
        )
        self.send_header("X-Request-ID", uid)
        self.end_headers()
        model = s.model if scenario != "swap" else "other"
        usage = {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}
        meta = {"model": model, "id": "chatcmpl-" + uid}

        def chunk(delta=None, finish=None, counts=None):
            item = dict(
                **meta,
                choices=[]
                if delta is None
                else [{"index": 0, "delta": delta, "finish_reason": finish}],
                usage=counts,
            )
            raw = (
                "data: " + json.dumps(item, ensure_ascii=False) + "\r\n\r\n"
            ).encode()
            self.wfile.write(raw[:1])
            self.wfile.write(raw[1:-4])
            self.wfile.write(raw[-4:])
            self.wfile.flush()

        tool = scenario in ("tools", "escape")
        args = (
            '{"city":"杭州"}'
            if scenario != "escape"
            else '{{"a":[{{"key":"{}"}}]}}'.format(
                "".join(f"\\u{ord(c):04x}" for c in s.secret)
            )
        )
        fn = {
            "id": "call_1",
            "type": "function",
            "function": {"name": "lookup", "arguments": args},
        }
        end = "tool_calls" if tool else "stop"
        if as_json:
            msg = {"role": "assistant", "content": None if tool else s.text}
            if tool:
                msg["tool_calls"] = [fn]
            item = dict(
                **meta,
                choices=[{"index": 0, "message": msg, "finish_reason": end}],
                usage=usage,
            )
            if scenario == "bad":
                item["choices"][0]["finish_reason"] = None
            if scenario == "bad_usage":
                usage["total_tokens"] = True
            if scenario == "reflect":
                msg["content"] = s.secret
            self.wfile.write(json.dumps(item).encode())
            return
        self.wfile.write(b": keep-alive\r\n\r\n")
        chunk({"role": "assistant", "content": ""})
        if getattr(s, "send_reasoning", False) and body.get("reasoning_effort") not in (
            None,
            "none",
        ):
            for part in ("检查", "所给信息。"):
                chunk({"reasoning_content": part})
                time.sleep(0.3)
        if tool:
            fn["function"]["arguments"] = args[:5]
            chunk({"tool_calls": [dict(index=0, **fn)]})
            chunk({"tool_calls": [{"index": 0, "function": {"arguments": args[5:]}}]})
        else:
            for part in s.parts:
                chunk({"content": part})
                if scenario == "drop":
                    return
                if s.delay:
                    time.sleep(s.delay)
        chunk({}, end)
        if "stream_options" in body:
            chunk(counts=usage)
        if scenario != "incomplete":
            self.wfile.write(b"data: [DONE]\r\n\r\n")


@contextmanager
def peer(model="team/custom:7b", parts=("你好，", "杭州。")):
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as s:
        s.model, s.parts, s.text = model, parts, "".join(parts)
        s.scenario, s.secret, s.book, s.delay = "ok", secrets.token_hex(24), [], 0
        s.base = f"http://127.0.0.1:{s.server_port}"
        th = Thread(target=s.serve_forever)
        th.start()
        try:
            yield s
        finally:
            s.shutdown()
            th.join()
