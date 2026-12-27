"""Loopback provider. Only counts requests and synthetic identifiers."""

import json
import secrets
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import uuid4

MODEL = "deepseek-flash"


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        try:
            self.respond()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass

    def respond(self):
        peer = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        generation = str(uuid4())
        request_id = str(uuid4())
        scenario = peer.scenario
        valid = (
            self.path == "/chat/completions"
            and self.headers["Authorization"] == "Bearer " + peer.secret
            and body["model"] == MODEL
            and body["stream"] is True
            and body["stream_options"]["include_usage"] is True
        )
        peer.book.append(
            {
                "source": peer.name,
                "gateway": self.headers["X-Client-Request-Id"],
                "provider": request_id,
                "generation": generation,
                "authorized": valid,
                "scenario": scenario,
                "ns": time.perf_counter_ns(),
            }
        )
        if not valid or scenario in (
            "unauthorized",
            "limit",
            "unavailable",
            "redirect",
        ):
            code = {"limit": 429, "unavailable": 503, "redirect": 307}.get(
                scenario, 401
            )
            self.send_response(code)
            if code == 307:
                self.send_header("Location", "/chat/completions")
            self.end_headers()
            self.wfile.write(peer.secret.encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header(
            "X-Request-ID", request_id if scenario != "reflect" else peer.secret
        )
        self.end_headers()

        def chunk(delta, finish=None, previous=generation, usage=None):
            self.wfile.write(
                (
                    "data: "
                    + json.dumps(
                        {
                            "id": previous,
                            "model": MODEL,
                            "choices": []
                            if delta is None
                            else [
                                {"index": 0, "delta": delta, "finish_reason": finish}
                            ],
                            "usage": usage,
                        }
                    )
                    + "\n\n"
                ).encode()
            )
            self.wfile.flush()

        tool = scenario in ("tools", "wrong_tool", "partial_tool")
        if tool:
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call01",
                            "type": "function",
                            "function": {"name": "lookup", "arguments": "{"},
                        }
                    ]
                }
            )
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call02" if scenario == "wrong_tool" else None,
                            "function": {
                                "arguments": "" if scenario == "partial_tool" else "}"
                            },
                        }
                    ]
                }
            )
        else:
            chunk(
                {
                    "content": peer.secret[:-1]
                    if scenario == "split_secret"
                    else (peer.secret[0] if scenario == "prefix" else peer.name)
                }
            )
            if scenario == "split_secret":
                chunk({"content": peer.secret[-1:]})
            if scenario == "drop":
                return
            if scenario == "delay":
                time.sleep(0.4)
            chunk(
                {
                    "content": ("" if scenario == "prefix" else ".")
                    if scenario != "reflect"
                    else peer.secret
                },
                previous=generation if scenario != "mixed" else "unexpected",
            )
        if scenario != "missing_finish":
            chunk(
                {},
                "tool_calls"
                if tool
                else {"length": "length", "filtered": "content_filter"}.get(
                    scenario, "stop"
                ),
            )
        if scenario != "unknown_usage":
            chunk(
                None,
                usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            )
        if scenario != "missing_done":
            self.wfile.write(b"data: [DONE]\n\n")


@contextmanager
def provider(name):
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as peer:
        peer.name = name
        peer.secret = secrets.token_hex(24)
        peer.book = []
        peer.scenario = "ok"
        peer.endpoint = f"http://127.0.0.1:{peer.server_port}/chat/completions"
        thread = Thread(target=peer.serve_forever)
        thread.start()
        try:
            yield peer
        finally:
            peer.shutdown()
            thread.join()
