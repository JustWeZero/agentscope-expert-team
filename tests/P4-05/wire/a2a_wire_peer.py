"""Independent loopback peer for A2A 1.0 wire tests. No application imports."""

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from secrets import token_hex
from types import SimpleNamespace


@contextmanager
def peer():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            is_card = self.path == "/card"
            authorized = self.headers.get("Authorization") == "Bearer " + service.token
            payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"null")
            service.calls.append((self.command, self.path, payload, authorized))
            if self.headers.get("A2A-Version") != "1.0":
                return self.send_error(400)
            if not is_card and not authorized:
                return self.send_error(401)
            if is_card and service.redirect:
                self.send_response(302)
                self.send_header("Location", service.endpoint)
                self.end_headers()
                return
            result = service.card if is_card else service.respond(self.path, payload)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if isinstance(result, list) else "application/json")
            self.end_headers()
            try:
                if isinstance(result, list):
                    for index, frame in enumerate(result):
                        if index in service.event_ids:
                            self.wfile.write(f"id: {service.event_ids[index]}\r\n".encode())
                        self.wfile.write(b"data: " + json.dumps(frame).encode() + b"\r\n\r\n")
                        self.wfile.flush()
                else:
                    self.wfile.write(json.dumps(result).encode())
            except OSError:
                pass

        do_POST = do_GET

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        base = f"http://127.0.0.1:{server.server_port}"
        service = SimpleNamespace(endpoint=base + "/agent", card_url=base + "/card", calls=[], event_ids={},
                                  token=token_hex(16), redirect=False)
        service.card = {
            "name": "乙仓", "description": "查询库存", "version": "1",
            "supportedInterfaces": [
                {"url": service.endpoint, "protocolBinding": binding, "protocolVersion": "1.0"}
                for binding in ("HTTP+JSON", "JSONRPC")
            ],
            "capabilities": {"streaming": True},
            "securitySchemes": {"api": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}},
            "securityRequirements": [{"schemes": {"api": {}}}],
            "defaultInputModes": ["text/plain", "image/png"],
            "defaultOutputModes": ["text/plain", "image/png"],
            "skills": [{"id": "stock", "name": "库存", "description": "按仓库查询", "tags": ["stock"]}],
        }
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield service
        finally:
            server.shutdown()
            thread.join()
