"""One execution slot, authenticated only to the private scheduler."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import AbstractContextManager
from threading import Event
from typing import Self
from uuid import UUID

import httpx
from pydantic import StrictBool, TypeAdapter

from contracts.tasks import Wire
from contracts.worker import Hello, Isolation, Offer, SandboxGrant, Ticket, Welcome

_offer = TypeAdapter(Offer | None)
_ticket = TypeAdapter(Ticket | None)
_grant = TypeAdapter(SandboxGrant | None)
_accepted = TypeAdapter(StrictBool)
Probe = Callable[[Ticket, Event], None]


class Worker(AbstractContextManager):
    holder: UUID
    interval: float

    def __init__(
        self,
        url: str,
        key: str,
        *,
        isolation: Isolation = "probe",
        pool_id: UUID | None = None,
        slot_id: UUID | None = None,
        agent_ready: bool = False,
    ):
        self._hello = Hello(
            v=1,
            capability="direct",
            isolation=isolation,
            pool_id=pool_id,
            slot_id=slot_id,
            agent_ready=agent_ready,
        )
        self._client = httpx.Client(
            base_url=url, headers={"Authorization": f"Bearer {key}"}, trust_env=False
        )

    def __enter__(self) -> Self:
        try:
            welcome = Welcome.model_validate_json(self._post("/hello", self._hello))
            self._client.headers["Authorization"] = f"Bearer {welcome.token}"
            self.holder = welcome.holder
            self.interval = welcome.interval
            return self
        except BaseException:
            self._client.close()
            raise

    def __exit__(self, *exc) -> None:
        self._client.close()

    def _post(self, path: str, body: Wire | None = None) -> bytes:
        data = (
            body.model_dump(mode="json", exclude_none=True)
            if body is not None
            else None
        )
        return self._client.post(path, json=data).raise_for_status().content

    def heartbeat(self) -> bool:
        return _accepted.validate_json(self._post("/heartbeat"))

    def retire(self) -> bool:
        return _accepted.validate_json(self._post("/retire"))

    def offer(self, wait: bool = False) -> Offer | None:
        return _offer.validate_json(self._post(f"/offer?wait={str(wait).lower()}"))

    def claim(self, offer: Offer) -> Ticket | None:
        ticket = _ticket.validate_json(self._post("/claim", offer))
        if ticket and (ticket.holder != self.holder or ticket.offer != offer):
            raise ValueError("scheduler returned a ticket for another claim")
        return ticket

    def start(self, ticket: Ticket) -> bool:
        return _accepted.validate_json(self._post("/start", ticket))

    def renew(self, ticket: Ticket) -> bool:
        return _accepted.validate_json(self._post("/renew", ticket))

    def check(self, ticket: Ticket) -> SandboxGrant | None:
        return _grant.validate_json(self._post("/sandbox/check", ticket))

    def finish(self, ticket: Ticket) -> bool:
        return _accepted.validate_json(self._post("/finish", ticket))

    def run_once(self, probe: Probe, *, wait_for_offer: bool = False) -> bool:
        """Run one cooperative probe. Failures leave the attempt for takeover."""
        if self._hello.isolation != "probe":
            raise RuntimeError("Sandbox workers cannot run probes")
        offer = self.offer(wait_for_offer)
        if offer is None:
            return False
        ticket = self.claim(offer)
        if ticket is None or not self.start(ticket):
            return False

        cancelled = Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(probe, ticket, cancelled)
            try:
                while wait([job], timeout=self.interval).not_done:
                    if not self.heartbeat() or not self.renew(ticket):
                        return False
                job.result()
            finally:
                if not job.done():
                    cancelled.set()
        return self.finish(ticket)

    def run(self, probe: Probe) -> None:
        while self.heartbeat():
            self.run_once(probe, wait_for_offer=True)
