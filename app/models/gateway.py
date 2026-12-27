"""Trusted service API. No inference loop, transport credentials or DB access in Sandbox."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from time import perf_counter
from uuid import UUID

import httpx
import psycopg
from agentscope.message import TextBlock
from agentscope.model import ChatResponse

from app.catalog.presets import load
from app.models.broker import Broker
from app.models.stream import Stream, events, identifier
from app.scheduler.queue import execution
from app.storage import scoped
from contracts.models import Blocked, Mode, Prompt
from contracts.worker import Ticket


@dataclass
class Result:
    mode: Mode
    outcome: str = "sending"
    request_id: UUID | None = None
    provider_request_id: str | None = None
    generation_id: str | None = None
    first_ms: float | None = None
    provider_ms: float = 0
    elapsed_ms: float = 0
    response: ChatResponse | None = field(default=None, repr=False)


def finish(db, result, final=None):
    usage = final.usage if final else None
    row = db.execute(
        """UPDATE model_call SET finished_at=clock_timestamp(),outcome=%s,
               provider_request_id=%s,generation_id=%s,input_tokens=%s,output_tokens=%s,first_ms=%s,provider_ms=%s
           WHERE request_id=%s AND outcome='sending'""",
        (
            result.outcome,
            result.provider_request_id,
            result.generation_id,
            usage.input_tokens if usage else None,
            usage.output_tokens if usage else None,
            result.first_ms,
            result.provider_ms,
            result.request_id,
        ),
    )
    if row.rowcount != 1:
        raise Blocked("ledger_conflict")


def notify(callback, *args):
    try:
        callback(*args)
    except Exception:  # noqa: BLE001 - callbacks cannot choose the terminal outcome
        raise Blocked("callback_failed") from None


class Gateway:
    def __init__(
        self, broker: Broker, *, timeout: float = 30, audit: Callable | None = None
    ):
        if not 0 < timeout <= 120:
            raise ValueError("invalid timeout")
        self.broker = broker
        self.timeout = timeout
        self.audit = audit

    async def call(
        self,
        db: psycopg.Connection,
        holder: UUID,
        ticket: Ticket,
        prompt: Prompt,
        on_delta: Callable[[ChatResponse], None],
    ) -> Result:
        """Use a dedicated idle autocommit connection. Only return a final after commit."""
        start = perf_counter()
        result = Result(self.broker.mode)
        msg = ticket.offer.message
        reserved = False

        def check_deadline():
            if perf_counter() - start >= self.timeout:
                raise TimeoutError

        def elapsed():
            return (perf_counter() - start) * 1000

        def delta(chunk):
            if result.first_ms is None:
                result.first_ms = elapsed()
            with execution(db, holder, ticket) as current:
                load(db, current, msg, self.broker)
            check_deadline()
            notify(on_delta, chunk)
            check_deadline()

        try:
            with execution(db, holder, ticket) as scope:
                expert, route = load(db, scope, msg, self.broker)
                check_deadline()
                row = db.execute(
                    """INSERT INTO model_call(scope_id,task_id,attempt_no,lease_epoch,step_no,binding_ref,mode)
                    VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING request_id""",
                    (
                        scope.scope_id,
                        int(msg.task_id),
                        msg.attempt_no,
                        int(ticket.offer.lease_epoch),
                        prompt.step_no,
                        msg.binding_ref,
                        route.mode,
                    ),
                ).fetchone()
                if not row:
                    raise Blocked("already_registered")
                result.request_id = row[0]
            reserved = True
            check_deadline()
            if route.mode == "deterministic":
                result.generation_id = str(result.request_id)
                block = TextBlock(text="确定性响应")
                delta(
                    ChatResponse(
                        id=result.generation_id,
                        is_last=False,
                        content=[block.model_copy()],
                    )
                )
                final = ChatResponse(
                    id=result.generation_id, is_last=True, content=[block]
                )
            else:
                async with asyncio.timeout(self.timeout - (perf_counter() - start)):
                    final = await self._request(
                        route, expert, prompt, result, delta, elapsed
                    )
            with execution(db, holder, ticket) as scope:
                load(db, scope, msg, self.broker)
                check_deadline()
                result.outcome = "completed"
                finish(db, result, final)
                check_deadline()
            reserved = False
            result.response = final
        except PermissionError:
            result.outcome = "execution_revoked"
        except Blocked as exc:
            result.outcome = exc.code
        except (TimeoutError, httpx.TimeoutException):
            result.outcome = "timeout"
        except asyncio.CancelledError:
            result.outcome = "cancelled"
            raise
        except httpx.HTTPError:
            result.outcome = "transport_unknown"
        except psycopg.errors.CheckViolation as exc:
            result.outcome = (
                "step_closed"
                if exc.diag.constraint_name == "model_step_closed"
                else "ledger_conflict"
            )
        except psycopg.Error:
            result.outcome = "ledger_unknown"
        except (
            ValueError,
            KeyError,
            AttributeError,
            TypeError,
            IndexError,
            RecursionError,
        ):
            result.outcome = "invalid_stream"
        except Exception:  # noqa: BLE001 - never forward provider or callback exception details
            result.outcome = "interrupted"
        finally:
            if reserved:
                try:
                    with scoped(db, scope):
                        finish(db, result)
                except (PermissionError, psycopg.Error, Blocked):
                    # If authority or DB is gone, the durable sending row still fences replay.
                    pass
            result.elapsed_ms = elapsed()
        return result

    async def _request(self, route, expert, prompt, result, delta, elapsed):
        key = self.broker.authorize(route).get_secret_value()
        stream = Stream(route.model, key)
        payload = {
            "model": route.model,
            "stream": True,
            "stream_options": {"include_usage": True},
            "messages": [
                {"role": "system", "content": expert.instructions},
                {"role": "user", "content": prompt.message},
            ],
        }
        if route.provider == "deepseek":
            payload["thinking"] = {"type": "disabled"}
        headers = {
            "Authorization": "Bearer " + key,
            "X-Client-Request-Id": str(result.request_id),
            "Accept-Encoding": "identity",
        }

        async def sending(_):
            if self.audit:
                notify(self.audit, "post", str(result.request_id), None, None)

        async with httpx.AsyncClient(
            trust_env=False,
            verify=self.broker.tls,
            follow_redirects=False,
            timeout=self.timeout,
            event_hooks={"request": [sending]},
        ) as client:
            start = perf_counter()
            local = 0
            try:
                async with client.stream(
                    "POST", route.endpoint, json=payload, headers=headers
                ) as response:
                    rid = response.headers.get("x-request-id") or response.headers.get(
                        "x-ds-trace-id"
                    )
                    if rid:
                        result.provider_request_id = identifier(rid, key)
                    code = response.status_code
                    if self.audit:
                        notify(
                            self.audit,
                            "response",
                            str(result.request_id),
                            code,
                            result.provider_request_id,
                        )
                    if code != 200:
                        raise Blocked(
                            {
                                401: "authentication",
                                403: "forbidden",
                                429: "rate_limited",
                            }.get(
                                code,
                                "upstream_unknown"
                                if code >= 500
                                else "upstream_rejected",
                            )
                        )
                    if (
                        response.headers.get("content-type", "")
                        .split(";")[0]
                        .strip()
                        .lower()
                        != "text/event-stream"
                    ):
                        raise Blocked("invalid_stream")
                    async for line in events(response):
                        seen = perf_counter()
                        if line == "[DONE]":
                            return stream.complete()
                        chunk = stream.ingest(line)
                        result.generation_id = stream.generation
                        if result.first_ms is None and (stream.text or stream.tools):
                            result.first_ms = elapsed()
                        if chunk:
                            delta(chunk)
                        local += perf_counter() - seen
                    raise Blocked("missing_terminal")
            finally:
                result.provider_ms = max(0, (perf_counter() - start - local) * 1000)
