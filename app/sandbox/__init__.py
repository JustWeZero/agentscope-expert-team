"""A trusted execution-pool process owns one slot. No Docker access in the API."""

import base64
import logging
import time
from contextlib import AbstractContextManager, contextmanager, suppress
from hashlib import sha256
from threading import Event, Lock, Thread
from typing import Self
from uuid import UUID, uuid4

import httpx
from pydantic import Field

from app.sandbox.runtime import Container, Runtime
from app.worker import Worker
from contracts.tasks import ExecutionMessage, Id, Version, Wire
from contracts.worker import SandboxGrant, Ticket

log = logging.getLogger(__name__)
MAX_BYTES = 256 * 1024


class Owner(Wire, frozen=True):
    org_id: Id
    workspace_id: Id
    principal_id: Id
    conversation_id: Id
    instance_id: Id
    scope_id: Id
    task_id: Id
    attempt_no: Version
    dispatch_sha256: str

    @classmethod
    def from_dispatch(
        cls,
        msg: ExecutionMessage,
        *,
        org_id: str,
        workspace_id: str,
        principal_id: str,
        conversation_id: str,
        instance_id: str,
    ) -> Self:
        """Use the same immutable identity for the live allocation and the manifest."""
        return cls(
            org_id=org_id,
            workspace_id=workspace_id,
            principal_id=principal_id,
            conversation_id=conversation_id,
            instance_id=instance_id,
            scope_id=msg.scope_id,
            task_id=msg.task_id,
            attempt_no=msg.attempt_no,
            dispatch_sha256=sha256(msg.model_dump_json().encode()).hexdigest(),
        )


class Handle(Wire, frozen=True):
    owner: Owner
    holder: UUID
    epoch: Id
    allocation: UUID


class FileVersion(Wire, frozen=True):
    """The caller supplies this pin independently of the untrusted file bytes."""

    owner: Owner
    path: str = Field(min_length=1, max_length=256)
    step: Version
    size: int = Field(ge=0, le=MAX_BYTES)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def _owner(ticket: Ticket, grant: SandboxGrant) -> Owner:
    return Owner.from_dispatch(
        ticket.offer.message, **grant.model_dump(exclude={"remaining"})
    )


def _write(path: str, data: bytes) -> dict:
    if not isinstance(data, bytes) or len(data) > MAX_BYTES:
        raise ValueError("file too large or invalid")
    return {"op": "write", "path": path, "data": base64.b64encode(data).decode("ascii")}


def readiness(runtime: Runtime) -> dict:
    info = runtime.preflight()
    runtime.reap()
    box = runtime.launch(uuid4(), 1, uuid4(), "1")
    try:
        if box.exchange({"op": "ping", "ttl": 3.0}) != {"ok": True}:
            raise RuntimeError("sandbox readiness failed")
        if runtime.agent_image:
            if (
                box.ready.get("agentscope") != "2.0.13"
                or box.ready.get("external_execution") != 1
            ):
                raise RuntimeError("sandbox agent unavailable")
        elif box.exchange({"op": "shell", "command": "pwd"}) != {"stdout": "/work"}:
            raise RuntimeError("sandbox readiness failed")
        return {**info, "cid": box.cid, "ready": box.ready}
    finally:
        box.close()


class Slot(AbstractContextManager):
    """One authenticated holder. Only trusted pool code may issue a new claim."""

    def __init__(self, runtime: Runtime, url: str, key: str):
        self.runtime = runtime
        self._worker = Worker(
            url,
            key,
            isolation="sandbox",
            pool_id=runtime.pool,
            slot_id=runtime.slot,
            agent_ready=bool(runtime.agent_image),
        )
        self._lock = Lock()
        self._stop = Event()
        self._ticket: Ticket | None = None
        self._handle: Handle | None = None
        self._box: Container | None = None
        self._last_release: Handle | None = None
        self._stop.set()

    def __enter__(self) -> Self:
        self.info = readiness(self.runtime)
        self._worker.__enter__()
        self._stop.clear()
        self._monitor = Thread(target=self._watch, daemon=True)
        self._monitor.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._monitor.join()
        try:
            with self._lock:
                self._shutdown()
        finally:
            self._worker.__exit__(*exc)

    @property
    def holder(self) -> UUID:
        return self._worker.holder

    @property
    def interval(self) -> float:
        return self._worker.interval

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def _destroy(self) -> None:
        if self._box is not None:
            self._box.close()
            self._last_release = self._handle
            self._box = self._handle = None

    def _shutdown(self) -> None:
        self._stop.set()
        self._ticket = None
        try:
            self._destroy()
        finally:
            with suppress(Exception):
                self._worker.retire()

    @contextmanager
    def _guard(self):
        with self._lock:
            if self.stopped:
                raise RuntimeError("sandbox slot offline")
            try:
                yield
            except PermissionError:
                raise
            except Exception:
                self._shutdown()
                raise

    def _lost(self) -> None:
        self._ticket = None
        self._destroy()
        raise PermissionError("sandbox authority expired")

    def _check(self, *, pulse: bool = True) -> Owner:
        started = time.monotonic()
        grant = self._worker.check(self._ticket)
        if grant is None:
            self._lost()
        owner = _owner(self._ticket, grant)
        ttl = min(4.0, grant.remaining - (time.monotonic() - started))
        if ttl <= 0 or self._handle and owner != self._handle.owner:
            self._lost()
        if self._box is not None and (
            not self._box.alive()
            or (
                pulse and self._box.exchange({"op": "ping", "ttl": ttl}) != {"ok": True}
            )
        ):
            raise RuntimeError("sandbox channel lost")
        return owner

    def _watch(self) -> None:
        next_beat = time.monotonic() + self._worker.interval
        while not self._stop.wait(min(0.5, self._worker.interval)):
            try:
                with self._guard():
                    if time.monotonic() >= next_beat:
                        if not self.runtime.available() or not self._worker.heartbeat():
                            raise RuntimeError("sandbox unavailable")
                        next_beat = time.monotonic() + self._worker.interval
                    if self._ticket is not None:
                        self._check()
            except PermissionError:
                log.info("Sandbox authority expired for holder %s", self.holder)
            except (RuntimeError, httpx.HTTPError, ValueError, OSError) as exc:
                log.error("Sandbox slot stopped (%s)", type(exc).__name__)
                return

    def claim(self) -> Ticket | None:
        with self._guard():
            if self._ticket is not None:
                raise PermissionError("slot occupied")
            if not self.runtime.available():
                raise RuntimeError("sandbox unavailable")
            offer = self._worker.offer()
            if offer is None:
                return None
            ticket = self._worker.claim(offer)
            if ticket is None or not self._worker.start(ticket):
                return None
            self._ticket = ticket.model_copy(deep=True)
            return ticket

    def renew(self, ticket: Ticket) -> None:
        with self._guard():
            if self._ticket is None or ticket != self._ticket:
                raise PermissionError("wrong ticket")
            if not self._worker.renew(self._ticket):
                self._lost()
            self._check()

    def detach(self, ticket: Ticket) -> None:
        """Forget a released ticket after platform finalization or authority loss."""
        with self._guard():
            if self._ticket is None:
                return  # The monitor already observed lost authority.
            if self._ticket != ticket or self._box is not None:
                raise PermissionError("wrong ticket or slot occupied")
            if self._worker.check(ticket) is not None:
                raise PermissionError("ticket still active")
            self._ticket = None

    def open(
        self, ticket: Ticket, *, restore: tuple[FileVersion, bytes] | None = None
    ) -> tuple[Handle, dict]:
        with self._guard():
            if self._box is not None or self._ticket is None or ticket != self._ticket:
                raise PermissionError("wrong ticket or slot occupied")
            owner = self._check()
            if restore is not None:
                pin, data = restore
                if (
                    pin.owner != owner
                    or pin.size != len(data)
                    or sha256(data).hexdigest() != pin.sha256
                ):
                    raise PermissionError("wrong file owner or digest")
            handle = Handle(
                owner=owner,
                holder=self.holder,
                epoch=self._ticket.offer.lease_epoch,
                allocation=uuid4(),
            )
            start = time.perf_counter_ns()
            self._box = self.runtime.launch(
                self.holder, int(handle.epoch), handle.allocation, owner.instance_id
            )
            self._handle = handle
            report = {
                "cid": self._box.cid,
                "ready": self._box.ready,
                "launch_ns": time.perf_counter_ns() - start,
            }
            self._check()
            if restore is not None:
                transfer_start = time.perf_counter_ns()
                result = self._box.exchange(_write(pin.path, data))
                report["transfer_ns"] = time.perf_counter_ns() - transfer_start
                if (
                    result.get("sha256") != pin.sha256
                    or result.get("bytes") != pin.size
                ):
                    raise RuntimeError("sandbox restore rejected")
                report["restored"] = result
                self._check(pulse=False)
            return handle, report

    def _require(self, handle: Handle) -> None:
        if self._handle is None or self._handle != handle:
            raise PermissionError("wrong sandbox allocation")

    def _request(self, handle: Handle, body: dict) -> dict:
        if body["op"] not in ("read", "write", "files") and bool(self.runtime.agent_image) != (
            body["op"] in ("infer", "complete", "feedback")
        ):
            raise PermissionError("operation unavailable")
        for key in ("path", "command"):
            if key in body and (not isinstance(body[key], str) or len(body[key]) > 256):
                raise PermissionError("invalid sandbox argument")
        with self._guard():
            self._require(handle)
            self._check()
            if (body.get("tools") or body["op"] == "feedback") and (
                self._box.ready.get("external_execution") != 1
            ):
                raise PermissionError("unsupported external tool protocol")
            result = self._box.exchange(body)
            self._check(pulse=False)
            if "error" in result:
                raise PermissionError("sandbox operation denied")
            return result

    def infer(
        self,
        handle: Handle,
        name: str,
        instructions: str,
        message: str,
        tools=None,
        agent_state=None,
    ) -> dict:
        return self._request(
            handle,
            {
                "op": "infer",
                "name": name,
                "instructions": instructions,
                "message": message,
                **({"tools": tools} if tools else {}),
                **({"agent_state": agent_state} if agent_state is not None else {}),
            },
        )

    def complete(self, handle: Handle, text: str, tool_calls=None) -> dict:
        body = {"op": "complete", "text": text}
        if tool_calls is not None:
            body["tool_calls"] = tool_calls
        return self._request(handle, body)

    def feedback(self, handle: Handle, reply_id: str, results: list) -> dict:
        return self._request(
            handle, {"op": "feedback", "reply_id": reply_id, "results": results}
        )

    def read(self, handle: Handle, path: str) -> bytes:
        reply = self._request(handle, {"op": "read", "path": path})
        return base64.b64decode(reply["data"], validate=True)

    def write(self, handle: Handle, path: str, data: bytes) -> dict:
        return self._request(handle, _write(path, data))

    def files(self, handle: Handle, *, operation: str, **fields) -> dict:
        return self._request(handle, {**fields, "op": "files", "operation": operation})

    def shell(self, handle: Handle, command: str, *, path: str | None = None) -> str:
        body = {"op": "shell", "command": command}
        if path is not None:
            body["path"] = path
        return self._request(handle, body)["stdout"]

    def release(self, handle: Handle) -> None:
        with self._guard():
            if self._last_release is not None and handle == self._last_release:
                return
            self._require(handle)
            self._destroy()

    def finish(self, handle: Handle) -> bool:
        if self.runtime.agent_image:
            raise PermissionError("only the platform can finish an agent task")
        with self._guard():
            self._require(handle)
            self._check()
            self._destroy()
            ticket, self._ticket = self._ticket, None
            return self._worker.finish(ticket)
