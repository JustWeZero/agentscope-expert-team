"""Start the existing HTTP API with no worker identity. Observe child starts."""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "P1-08"))
from run import server

starts = []


def audit(event, args):
    if event in {
        "subprocess.Popen",
        "os.exec",
        "os.spawn",
        "os.system",
        "os.startfile",
        "os.fork",
    }:
        starts.append(event)


auth, tasks = json.loads(input())
sys.addaudithook(audit)
with server(auth, tasks) as (base, timings):
    print(json.dumps([os.getpid(), base]))
    input()
print(json.dumps({"child_events": starts, "requests": len(timings)}))
