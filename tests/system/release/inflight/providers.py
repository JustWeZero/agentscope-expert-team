"""Private TLS test providers. The MCP journal runs outside the application DB."""

import json
import sqlite3
import ssl
import threading
import time
from pathlib import Path
from uuid import uuid4

import warehouse
from peer import MODEL, Handler, ThreadingHTTPServer

FOLDER = Path("/fixtures")


class Model(Handler):
    def reply(self):
        # The inherited verification exchange uses a single read_record tool.
        from io import BytesIO

        raw = self.rfile.read(int(self.headers["Content-Length"]))
        body = json.loads(raw)
        tools = {tool["function"]["name"] for tool in body.get("tools", [])}
        if "read_record" in tools:
            self.rfile = BytesIO(raw)
            return super().reply()
        if not self.authorized():
            self.send_error(401)
            return
        generation = "gen_" + uuid4().hex
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("X-Request-ID", uuid4().hex)
        self.end_headers()
        args = [
            json.loads(m["content"]) for m in body["messages"] if m["role"] == "tool"
        ]
        call = None
        text = "已确认北区调拨 7 件。"
        if "start_job" in tools:
            if not args:
                call = ("start_job", {"arguments": {"quantity": 7}})
            elif len(args) == 1:
                call = ("ask_user", {"question": "确认哪个区域的调拨？"})
            elif len(args) == 2:
                call = ("read_job", {"job_id": args[0]["job_id"]})
        elif "ask_user" in tools and not args:
            call = ("ask_user", {"question": "请确认盘点区域。"})
        elif any("slow-" in str(m["content"]) for m in body["messages"]):
            print("slow", flush=True)
            deadline = time.monotonic() + 64
            while not (FOLDER / "finish").exists() and time.monotonic() < deadline:
                time.sleep(0.1)
        if call:
            name, payload = call
            call = {
                "name": name,
                "arguments": json.dumps(payload),
                "call_id": "call_" + uuid4().hex,
            }
        print("model", call["name"] if call else "answer", flush=True)
        self.chat(generation, "" if call else text, call, True)


def tls(name):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(FOLDER / (name + ".pem"), FOLDER / "key.pem")
    return context


with ThreadingHTTPServer(("0.0.0.0", 8443), Model) as model:
    model.model = MODEL
    model.secret = (FOLDER / "model_token").read_text()
    model.book = []
    model.scenario = "ok"
    valid, expired = tls("valid"), tls("expired")

    def select(sock, name, ctx):
        sock.context = expired if (FOLDER / "expire").exists() else valid

    valid.set_servername_callback(select)
    model.socket = valid.wrap_socket(model.socket, server_side=True)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    with warehouse.HTTPServer(("0.0.0.0", 9443), warehouse.Handler) as mcp:
        mcp.db = sqlite3.connect("/tmp/warehouse.db", isolation_level=None)
        warehouse.Warehouse(mcp.db, "jobs")
        mcp.db.execute(
            "UPDATE config SET digest=?",
            (
                warehouse.sha256(
                    ("Bearer " + (FOLDER / "mcp_token").read_text()).encode()
                ).digest(),
            ),
        )
        mcp.socket = tls("valid").wrap_socket(mcp.socket, server_side=True)
        mcp.serve_forever()
