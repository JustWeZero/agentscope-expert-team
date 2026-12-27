"""Observe AgentScope's public ChatModelBase wrapper over a loopback SSE endpoint."""

import asyncio
import json
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import agentscope
import httpx
import openai
from agentscope.credential import OpenAICredential
from agentscope.message import UserMsg
from agentscope.model import OpenAIChatModel


class Stub(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        scenario = body["model"]
        self.server.count += 1
        if scenario == "overload":
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def chunk(delta, reason=None, usage=None):
            item = {
                "id": "local-generation",
                "object": "chat.completion.chunk",
                "model": scenario,
                "created": 1,
                "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
                "usage": usage,
            }
            self.wfile.write(f"data: {json.dumps(item)}\n\n".encode())

        if scenario == "tools":
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "T",
                            "type": "function",
                            "function": {"name": "fixture", "arguments": "{"},
                        }
                    ]
                }
            )
            chunk({"tool_calls": [{"index": 0, "function": {"arguments": "}"}}]})
        else:
            chunk({"content": "synthetic"})
        if scenario != "eof":
            chunk(
                {},
                {"tools": "tool_calls", "length": "length"}.get(scenario, "stop"),
                {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            )
            if scenario != "no_done":
                self.wfile.write(b"data: [DONE]\n\n")


async def observe():
    assert agentscope.__version__ == "2.0.13"
    with ThreadingHTTPServer(("127.0.0.1", 0), Stub) as server:
        server.count = 0
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            for scenario in ["stop", "tools", "length", "eof", "no_done", "overload"]:
                async with httpx.AsyncClient(trust_env=False) as client:
                    model = OpenAIChatModel(
                        OpenAICredential(
                            api_key=secrets.token_hex(20),
                            base_url=f"http://127.0.0.1:{server.server_port}/v1",
                        ),
                        scenario,
                        max_retries=0,
                        client_kwargs={"max_retries": 0, "http_client": client},
                    )
                    frames = []
                    n = server.count
                    try:
                        stream = await model(
                            [UserMsg(name="client", content="synthetic")]
                        )
                        async for item in stream:
                            frames.append(
                                {
                                    "last": item.is_last,
                                    "reason": item.finished_reason,
                                    "usage": [
                                        item.usage.input_tokens,
                                        item.usage.output_tokens,
                                    ]
                                    if item.usage
                                    else None,
                                    "blocks": [
                                        type(block).__name__ for block in item.content
                                    ],
                                }
                            )
                    except (EOFError, openai.InternalServerError) as exc:
                        assert (scenario, type(exc).__name__) in [
                            ("overload", "InternalServerError"),
                            ("eof", "EOFError"),
                        ]
                        frames.append({"error": type(exc).__name__})
                    assert server.count == n + 1
                    print(
                        json.dumps(
                            {
                                "version": agentscope.__version__,
                                "scenario": scenario,
                                "requests": server.count - n,
                                "frames": frames,
                            }
                        )
                    )
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    asyncio.run(observe())
