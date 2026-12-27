"""Synthetic loopback provider. Credentials never enter the evidence book."""

import json
import secrets
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import sleep
from uuid import uuid4

MODEL = "team/fixed:7b"
TEXT = "正在查找编号。"
ARGS = '{ "object_id": "lab", "field": "short" }'


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path != "/v1/models":
            self.send_error(404)
            return
        self.send_response(200 if self.authorized() else 401)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"data": [{"id": self.server.model}]}).encode())

    def authorized(self):
        return self.headers["Authorization"] == "Bearer " + self.server.secret

    def do_POST(self):
        try:
            self.reply()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def reply(self):
        s = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        protocol = "responses" if self.path.endswith("/responses") else "chat"
        last = body.get("messages", body.get("input"))[-1]
        second = last.get("role") == "tool" or last.get("type") == "function_call_output"
        scenario = s.scenario
        request = uuid4().hex
        generation = "gen_" + request
        status = 200 if self.authorized() else 401
        if second and scenario == "feedback":
            status = 503
        note = {
            "path": self.path, "protocol": protocol, "body": body,
            "client": self.headers.get("X-Client-Request-Id"), "provider": request,
            "generation": generation, "status": status, "second": second,
        }
        s.book.append(note)
        if second:
            text = json.loads(last.get("content", last.get("output")))["value"]
            if scenario == "wrong_answer":
                text = "wrong"
        else:
            text = TEXT
        if scenario == "slow":
            sleep(s.delay)
        stream = body.get("stream", False)
        self.send_response(status)
        self.send_header("X-Request-ID", request)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        self.end_headers()
        if status != 200:
            return
        args = ARGS if scenario != "tamper" else ARGS.replace("lab", "other")
        if scenario == "partial":
            args = args[:-1]
        call = {"name": "read_record", "arguments": args, "call_id": "call_" + request}
        if scenario == "secret":
            text = s.secret
        if protocol == "chat":
            self.chat(generation, text, None if second else call, stream)
        else:
            self.responses(generation, text, None if second else call, stream)

    def send(self, value, *, event=None, document=False):
        raw = json.dumps(value, ensure_ascii=False)
        if not document:
            raw = (f"event: {event}\r\n" if event else "") + "data: " + raw + "\r\n\r\n"
        data = raw.encode()
        split = max(1, data.find(TEXT.encode()) + 1)
        self.wfile.write(data[:split])
        self.wfile.write(data[split:])
        self.wfile.flush()

    def chat(self, generation, text, call, stream):
        s = self.server
        base = {"id": generation, "model": s.model}
        message = {"role": "assistant", "content": text}
        if call:
            fn = {"name": call["name"], "arguments": call["arguments"]}
            item = {"type": "function", "id": call["call_id"], "function": fn}
            message["tool_calls"] = [item]
        reason = "tool_calls" if call else "stop"
        if s.scenario == "length":
            reason = "length"
        if not stream:
            self.send(dict(base, choices=[{"index": 0, "message": message, "finish_reason": reason}]), document=True)
            return

        def frame(part, finish=None):
            self.send(dict(base, choices=[{"index": 0, "delta": part, "finish_reason": finish}]))

        frame({"role": "assistant", "content": text[:2]})
        if s.scenario == "mixed":
            base["id"] = "other"
        if call:
            first = dict(item, index=0, function=dict(fn, arguments=fn["arguments"][:7]))
            tail = {"index": 0, "function": {"arguments": fn["arguments"][7:]}}
            if s.scenario == "wrong_id":
                tail["id"] = "other"
            frame({"content": text[2:], "tool_calls": [first]})
            frame({"tool_calls": [tail]})
        else:
            frame({"content": text[2:]})
        frame({}, reason)
        if s.scenario != "missing":
            self.wfile.write(b"data: [DONE]\n\n")


@contextmanager
def peer(model=MODEL):
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as service:
        service.base = f"http://127.0.0.1:{service.server_port}/v1"
        service.model = model
        service.secret = secrets.token_hex(24)
        service.book = []
        service.scenario = "ok"
        service.delay = 0.1
        thread = Thread(target=service.serve_forever, daemon=True)
        thread.start()
        try:
            yield service
        finally:
            service.shutdown()
            thread.join()
