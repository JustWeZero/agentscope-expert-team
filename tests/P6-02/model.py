"""Isolated test peer. Reuse the P1 two-call provider probe over private TLS."""

import ssl
import time
from pathlib import Path

from peer import MODEL, Handler, ThreadingHTTPServer


class Provider(Handler):
    def chat(self, generation, text, call, stream):
        if not self.server.book[-1]["body"].get("tools"):
            time.sleep(0.7)
            self.send(
                {
                    "id": generation,
                    "model": MODEL,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"reasoning_content": "PRIVATE_REASON_MARKER"},
                            "finish_reason": None,
                        }
                    ],
                }
            )
            text, call = "7", None
        print("accepted", flush=True)
        super().chat(generation, text, call, stream)


context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/peer/ca.pem", "/peer/key.pem")
with ThreadingHTTPServer(("0.0.0.0", 8443), Provider) as server:
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.model = MODEL
    server.secret = Path("/peer/credential").read_text()
    server.book = []
    server.scenario = "ok"
    server.serve_forever()
