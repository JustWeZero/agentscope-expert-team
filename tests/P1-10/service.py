"""Launch the production scheduler with independent random credentials and clocks."""

import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.scheduler import create_app

dsn, probe, sandbox, health, lease = json.loads(input())
app = create_app(dsn, probe, sandbox_key=sandbox, health=health, lease=lease)
with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning"))

    def control():
        while not server.started:
            time.sleep(0.01)
        print(json.dumps([os.getpid(), sock.getsockname()[1]]), flush=True)
        sys.stdin.readline()
        server.should_exit = True

    threading.Thread(target=control, daemon=True).start()
    server.run(sockets=[sock])
