"""Deployment entry point. Standard input is a private channel from trusted pool code."""

import argparse
import base64
import json
import os
import sys
import time
from queue import Empty, Queue
from threading import Thread
from uuid import UUID

import httpx
from pydantic import BaseModel

from app.sandbox import FileVersion, Handle, Slot, readiness
from app.sandbox.runtime import Runtime
from contracts.worker import Ticket


def send(value):
    def encode(item):
        if isinstance(item, BaseModel):
            return item.model_dump(mode="json")
        raise TypeError

    print(json.dumps(value, default=encode, separators=(",", ":")), flush=True)


def dispatch(slot: Slot, request: dict):
    def parse(kind, value):
        return kind.model_validate_json(json.dumps(value))

    op = request.pop("op")
    if op == "claim" and not request:
        return slot.claim()
    if op == "renew" and request.keys() == {"ticket"}:
        return slot.renew(parse(Ticket, request["ticket"]))
    if op == "detach" and request.keys() == {"ticket"}:
        return slot.detach(parse(Ticket, request["ticket"]))
    if op == "open":
        ticket = parse(Ticket, request.pop("ticket"))
        if not request:
            return slot.open(ticket)
        if request.keys() == {"pin", "data"}:
            pin = parse(FileVersion, request["pin"])
            return slot.open(
                ticket, restore=(pin, base64.b64decode(request["data"], validate=True))
            )
        raise PermissionError
    handle = parse(Handle, request.pop("handle"))
    if op == "release" and not request:
        return slot.release(handle)
    if op == "infer" and request.keys() in (
        {"name", "instructions", "message"},
        {"name", "instructions", "message", "tools"},
        {"name", "instructions", "message", "tools", "agent_state"},
    ):
        return slot.infer(handle, **request)
    if op == "complete" and request.keys() in ({"text"}, {"text", "tool_calls"}):
        return slot.complete(handle, **request)
    if op == "feedback" and request.keys() == {"reply_id", "results"}:
        return slot.feedback(handle, **request)
    if op == "finish" and not request:
        return slot.finish(handle)
    if op == "read" and request.keys() == {"path"}:
        return base64.b64encode(slot.read(handle, request["path"])).decode("ascii")
    if op == "files" and "operation" in request:
        return slot.files(handle, **request)
    if op == "write" and request.keys() == {"path", "data"}:
        return slot.write(
            handle, request["path"], base64.b64decode(request["data"], validate=True)
        )
    if op == "shell" and request.keys() in ({"command"}, {"command", "path"}):
        return slot.shell(handle, **request)
    raise PermissionError


def _input(frames: Queue, limit: int):
    with open(sys.stdin.fileno(), "rb", closefd=False) as stream:
        while True:
            line = stream.readline(limit)
            frames.put(line)
            if not line.endswith(b"\n"):
                return


def serve(slot: Slot):
    with slot:
        send(
            {
                "pid": os.getpid(),
                "holder": str(slot.holder),
                "info": slot.info,
                "interval": slot.interval,
            }
        )
        frames = Queue(maxsize=1)
        limit = (512 if slot.runtime.agent_image else 360) * 1024
        Thread(target=_input, args=(frames, limit), daemon=True).start()
        while not slot.stopped:
            try:
                line = frames.get(timeout=0.2)
            except Empty:
                continue
            if not line:
                return
            if not line.endswith(b"\n"):
                raise RuntimeError("invalid frame")
            try:
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise TypeError
                result = dispatch(slot, request)
            except (ValueError, KeyError, TypeError, PermissionError, RecursionError):
                send({"error": "denied"})
            else:
                send({"result": result})
        raise RuntimeError("sandbox slot offline")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=["check", "serve", "reap", "watch"])
    parser.add_argument("--pool", type=UUID, required=True)
    parser.add_argument("--slot", type=UUID)
    parser.add_argument("--context", required=True)
    parser.add_argument("--arch", choices=["amd64", "arm64"], required=True)
    parser.add_argument("--emulate", action="store_true", help="lab use only")
    parser.add_argument("--agent-image", help="offline AgentScope image digest")
    parser.add_argument("--url", help="private scheduler URL")
    args = parser.parse_args()
    if args.action in ("check", "serve") and not args.slot:
        parser.error("--slot required")
    if args.action == "serve" and (not args.url or not os.environ.get("SANDBOX_KEY")):
        parser.error("--url and SANDBOX_KEY required")
    runtime = Runtime(
        args.pool,
        args.slot or args.pool,
        context=args.context,
        arch=args.arch,
        emulate=args.emulate,
        agent_image=args.agent_image,
    )
    if args.action == "check":
        send(readiness(runtime))
    elif args.action == "serve":
        serve(Slot(runtime, args.url, os.environ.pop("SANDBOX_KEY")))
    elif args.action == "reap":
        send({"removed": runtime.reap()})
    else:
        while True:
            try:
                removed = runtime.reap()
                if removed:
                    send({"removed": removed})
            except RuntimeError:
                send({"error": "inventory_unconfirmed"})
            time.sleep(2)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, httpx.HTTPError, OSError, ValueError) as exc:
        send({"error": "executor_unavailable", "reason": type(exc).__name__})
        raise SystemExit(1) from None
