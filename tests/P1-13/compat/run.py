"""Run --before against 40d5b7d. Both rounds use real HTTP, PostgreSQL and synthetic secrets."""

import asyncio
import hashlib
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from peer import peer
from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-11")]
from lab import ADMIN, MEMBER, lab, start

from app.catalog.presets import publish
from app.models.broker import Broker, Connection
from app.models.gateway import Gateway
from contracts.models import Prompt


def emit(case, **data):
    print(
        json.dumps(
            dict(utc=datetime.now(UTC).isoformat(), case=case, **data), default=str
        ),
        flush=True,
    )


def reject(action):
    try:
        action()
    except ValueError:
        return
    raise AssertionError("unexpected route")


async def run(before):
    if not before:
        from lab import probe

    with lab() as fixture, peer() as a, peer(parts=("独立", "来源")) as b:
        admin, _, db = fixture

        def route(s, name="vendor-a"):
            return Connection(
                MEMBER,
                uuid4(),
                name,
                s.model,
                "controlled",
                s.base + "/chat/completions",
                uuid4(),
            )

        def bind(s, r):
            broker = Broker("controlled", [(r, SecretStr(s.secret))])
            expert = publish(admin, ADMIN, broker, r)
            return Gateway(broker), start(*fixture, MEMBER, expert)

        async def check(s, session, step, scenario, expected="completed"):
            gw, ticket = session
            s.scenario = scenario
            count = len(s.book)
            deltas = []
            prompt = (
                Prompt(step_no=step, message="Reply OK.")
                if before
                else probe(admin, ticket, step)
            )
            res = await gw.call(
                db, *ticket, prompt, lambda d: deltas.append(d.content[0].text)
            )
            row = admin.execute(
                "SELECT outcome,input_tokens,output_tokens,provider_request_id FROM model_call WHERE request_id=%s",
                (res.request_id,),
            ).fetchone()
            assert row[0] == res.outcome and row[3] == s.book[-1]["provider"]
            assert s.secret not in repr(res) and s.secret not in "".join(deltas)
            again = await gw.call(db, *ticket, prompt, lambda _: None)
            assert again.outcome == "already_registered" and len(s.book) == count + 1
            if not before:
                assert again.request_id == res.request_id and again.response is None
            emit(
                scenario,
                request=s.book[-1],
                outcome=res.outcome,
                ledger=row,
                frames=len(deltas),
                terminal=bool(res.response),
                post_count=len(s.book) - count,
                elapsed_ms=res.elapsed_ms,
                provider_ms=res.provider_ms,
                first_ms=res.first_ms,
            )
            assert res.outcome == expected and s.book[-1]["authorized"]
            if expected == "completed":
                assert res.response.is_last
                if scenario == "tools":
                    assert json.loads(res.response.content[0].input) == {"city": "杭州"}
                elif scenario != "escape":
                    assert res.response.content[0].text == s.text
                    if s.book[-1]["stream"]:
                        assert "".join(deltas) == s.text
                    else:
                        assert not deltas
                assert row[1:3] == ((None, None) if scenario == "strict" else (5, 3))
            else:
                assert not res.response

        r = route(a)
        if before:
            reject(lambda: replace(r, endpoint=a.base + "/v1/chat/completions"))
            reject(
                lambda: replace(
                    r,
                    mode="live",
                    endpoint="https://models.example.com/v1/chat/completions",
                )
            )
            emit("unsupported", v1=True, custom_live=True)
            session = bind(a, r)
            for i, (case, outcome) in enumerate(
                [
                    ("ok", "completed"),
                    ("strict", "upstream_rejected"),
                    ("json", "invalid_stream"),
                    ("tools", "completed"),
                    ("escape", "completed"),
                ],
                1,
            ):
                await check(a, session, i, case, outcome)
            assert all(x["stream"] and "stream_options" in x["fields"] for x in a.book)
            return
        from app.models.broker import chat_endpoint

        for base in (
            "http://example.org/v1",
            "https://127.0.0.1/v1",
            "https://user@host.org/v1",
            "https://a.org/../v1",
            "https://a.org/%2e",
            "https://a.org/v1?x",
            "https://a.org/#x",
            "https://a.org/v1/responses",
            "https://a.org/v1/completions",
        ):
            reject(lambda base=base: chat_endpoint(base))
        v1 = chat_endpoint("https://models.example.org/api/v1/")
        live = replace(r, mode="live", endpoint=v1)
        reject(lambda: Broker("live", [(live, SecretStr(a.secret))]))
        Broker(
            "live",
            [(live, SecretStr(a.secret))],
            allowed_bases={"https://models.example.org/api/v1"},
        )
        reject(lambda: replace(live, provider="deepseek"))
        from app.models.gateway import destination
        from contracts.models import Blocked

        loop = asyncio.get_running_loop()
        with patch.object(loop, "getaddrinfo") as lookup:
            lookup.return_value = [(None, None, None, None, ("1.1.1.1", 443))]
            headers = {}
            url, ext = await destination(live, headers)
            assert (
                url.host == "1.1.1.1"
                and headers["Host"] == ext["sni_hostname"] == "models.example.org"
            )
            lookup.return_value += [(None, None, None, None, ("127.0.0.1", 443))]
            try:
                await destination(live, {})
                raise AssertionError("accepted private DNS answer")
            except Blocked as error:
                assert error.code == "forbidden"
        emit("approved_only", non_chat_rejected=True, dns_injection_rejected=True)
        public = Broker(
            "live",
            [(live, SecretStr(a.secret))],
            allowed_bases={"https://models.example.org/api/v1"},
        )
        frozen = publish(admin, ADMIN, public, live)
        auth = start(*fixture, MEMBER, frozen)

        def revoke_on_lookup(*args, **kwargs):
            admin.execute(
                "UPDATE model_binding SET revoked_at=clock_timestamp() WHERE binding_ref=%s",
                (frozen.binding_ref,),
            )
            return [(None, None, None, None, ("1.1.1.1", 443))]

        with (
            patch.object(loop, "getaddrinfo", side_effect=revoke_on_lookup),
            patch("httpx.AsyncClient.stream") as post,
        ):
            denied = await Gateway(public).call(
                db, *auth, probe(admin, auth, 1, "Revoked"), lambda _: None
            )
            assert denied.outcome == "binding_revoked" and not post.called
            emit(
                "revoked_while_resolving",
                outcome=denied.outcome,
                post_count=post.call_count,
            )
        r = replace(r, endpoint=a.base + "/v1/chat/completions")
        session = bind(a, r)
        for i, (case, outcome) in enumerate(
            [
                ("ok", "completed"),
                ("strict", "upstream_rejected"),
                ("json", "invalid_stream"),
                ("tools", "completed"),
                ("escape", "sensitive_response"),
                ("swap", "unexpected_source"),
                ("drop", "missing_terminal"),
                ("incomplete", "missing_terminal"),
            ],
            1,
        ):
            await check(a, session, i, case, outcome)
        assert all(
            x["path"] == "/v1/chat/completions"
            and x["model"] == a.model
            and "thinking" not in x["fields"]
            for x in a.book
        )
        minimal = replace(r, include_usage=False)
        assert minimal.fingerprint() != r.fingerprint()
        await check(a, bind(a, minimal), 1, "strict")
        plain = replace(minimal, stream=False)
        assert plain.fingerprint() != minimal.fingerprint()
        session = bind(a, plain)
        for i, (case, outcome) in enumerate(
            [
                ("ok", "completed"),
                ("tools", "completed"),
                ("bad", "missing_finish"),
                ("bad_usage", "invalid_usage"),
                ("reflect", "sensitive_response"),
                ("escape", "sensitive_response"),
            ],
            1,
        ):
            await check(a, session, i, case, outcome)
            assert (
                set(a.book[-1]["fields"]) == {"model", "messages", "stream"}
                and not a.book[-1]["stream"]
            )
        await check(
            b,
            bind(
                b,
                replace(route(b, "vendor-b"), endpoint=b.base + "/v1/chat/completions"),
            ),
            1,
            "ok",
        )
        assert len(b.book) == 1
        await check(b, bind(b, route(b, "deepseek")), 1, "ok")
        assert b.book[-1]["thinking"] == {"type": "disabled"}
        emit("isolated", a=len(a.book), b=len(b.book))


if __name__ == "__main__":
    assert __debug__
    before = sys.argv[1:] == ["--before"]
    emit(
        "environment",
        before=before,
        sha256={
            p.name: hashlib.sha256(p.read_text("utf8").encode()).hexdigest()
            for p in (ROOT / "app/models").glob("*.py")
        },
    )
    asyncio.run(run(before))
    emit("PASS", shutdown=True)
