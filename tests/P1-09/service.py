"""Launch the private scheduler on a fresh loopback port in a separate process."""

import os
import socket
import sys
import threading
import time
from pathlib import Path

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.scheduler import create_app

if __name__ == "__main__":
    app = create_app(
        os.environ["SCHEDULER_DATABASE_URL"],
        os.environ["WORKER_KEY"],
        health=float(sys.argv[1]),
        lease=float(sys.argv[2]),
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="warning", access_log=False)
        )

        def control():
            while not server.started:
                if server.should_exit:
                    return
                time.sleep(0.01)
            print(os.getpid(), port, flush=True)
            sys.stdin.readline()
            server.should_exit = True

        threading.Thread(target=control, daemon=True).start()
        server.run(sockets=[sock])
