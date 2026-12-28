"""One request to a deployment-approved URL. Never retry a send."""

import asyncio
import json
import re
from contextlib import asynccontextmanager
from dataclasses import replace

import httpx2

from app.connectors import security


class WireError(Exception):
    def __init__(self, code, *, submitted=False, result=None):
        super().__init__(code)
        self.code = code
        self.submitted = submitted
        self.result = result


def site_for(url):
    try:
        return security.target(url)
    except security.SecurityError:
        raise WireError("a2a_destination") from None


def decode(raw, token):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError
        return obj

    try:
        data = json.loads(raw, object_pairs_hook=unique)
        serialized = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        if not isinstance(data, dict) or b"\\u0000" in serialized or (
            token and json.dumps(token)[1:-1].encode() in serialized
        ):
            raise ValueError
        return data
    except (ValueError, RecursionError):
        raise WireError("a2a_response") from None


@asynccontextmanager
async def request(site, token, *, timeout, suffix="", body=None, stream=False, authorize=None):
    headers = {
        "Accept": "text/event-stream" if stream else "application/json, application/a2a+json",
        "Accept-Encoding": "identity",
        "A2A-Version": "1.0",
    }
    if token is not None:
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,4096}", token):
            raise WireError("a2a_credential")
        headers["Authorization"] = "Bearer " + token
    if suffix:
        site = replace(site, url=site.url.copy_with(raw_path=site.url.raw_path.rstrip(b"/") + suffix.encode()))
    submitted = False
    try:
        async with asyncio.timeout(timeout):
            transport = security.network.Transport(site, await site.resolve(), token, limit=2 * 1024**2)
            async with httpx2.AsyncClient(
                transport=transport, timeout=timeout, headers=headers, trust_env=False, follow_redirects=False
            ) as client:
                if authorize and authorize() is not None:
                    raise WireError("a2a_denied")
                submitted = body is not None
                async with client.stream("POST" if submitted else "GET", site.url, json=body) as response:
                    mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    allowed = ("text/event-stream",) if stream else ("application/json", "application/a2a+json")
                    if response.status_code != 200 or mime not in allowed:
                        raise WireError("a2a_response")
                    yield response
    except WireError as error:
        error.submitted |= submitted
        raise
    except (httpx2.HTTPError, security.SecurityError, OSError, UnicodeError, TimeoutError) as error:
        code = "a2a_timeout" if isinstance(error, (TimeoutError, httpx2.TimeoutException)) else "a2a_unavailable"
        raise WireError(code, submitted=submitted) from None
