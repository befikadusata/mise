"""Adapter foundations: the HTTP seam and error classification.

Two things live here that must not be duplicated per adapter:

1. **The base-URL seam.** `MOCK_MODE` changes where requests go, never what the
   adapter does. The production code path is the one exercised by the demo
   (docs/adr/0002-adapter-seam.md).
2. **Error classification.** Retrying a 400 forever is a bug that looks like
   resilience, so every failure is classified before the worker sees it
   (docs/05-reliability.md#retry-policy).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from .. import budget
from ..config import get_settings


class ErrorClass:
    RETRYABLE = "retryable"
    RATE_LIMITED = "rate_limited"
    TERMINAL = "terminal"
    AUTH = "auth"


class AdapterError(Exception):
    """A classified vendor failure.

    `retry_after` carries the delay *the API asked for* — honouring it beats any
    backoff curve we invent, because the vendor knows when its window resets.
    """

    def __init__(
        self,
        error_class: str,
        message: str,
        *,
        retry_after: float | None = None,
        status: int | None = None,
    ):
        super().__init__(message)
        self.error_class = error_class
        self.message = message
        self.retry_after = retry_after
        self.status = status
        # Populated by VendorClient on the way out. Without this the audit
        # trail would be empty on exactly the path it exists for.
        self.calls: list[Call] = []


@dataclass
class Call:
    """One vendor HTTP exchange, as recorded in `step_attempts`."""

    request: dict
    response_status: int | None = None
    response_body: Any = None
    latency_ms: int = 0


@dataclass
class Result:
    """What an adapter action returns.

    `remote_id` + `resource_type` are what get written to the idempotency
    ledger. An action that creates nothing (posting a message, scheduling a
    sequence) leaves them None and is simply re-executed on replay.

    `output` is business data other steps template against, so it stays clean
    JSON; the HTTP exchanges ride along separately in `calls` for the audit
    trail.
    """

    output: dict
    remote_id: str | None = None
    resource_type: str | None = None
    calls: list[Call] = field(default_factory=list)


@dataclass
class VendorClient:
    """Thin HTTP wrapper that records every exchange for the audit trail.

    `body_classifier` exists because two of the three vendors report failure
    with HTTP 200: Monday returns an `errors` array, Slack returns
    `{"ok": false}`. Checking only the status code would mark both as success.
    """

    adapter: str
    body_classifier: Callable[[int, Any], None] | None = None
    calls: list[Call] = field(default_factory=list)

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
        params: dict | None = None,
        headers: dict | None = None,
        content: bytes | None = None,
        record: dict | None = None,
    ) -> Any:
        """Send one request and record the exchange.

        `content` carries a body that is not JSON — a file upload. When it is
        used, `record` is what goes in the audit trail *instead of* the body:
        the attempt inspector is a debugging tool, and a megabyte of
        base64-mangled PDF in a database row helps nobody and costs everybody.
        """
        settings = get_settings()
        url = settings.endpoint(self.adapter).rstrip("/") + path

        # No header at all when there is no token, rather than an empty bearer.
        # A local model needs no credential, and `Authorization: Bearer ` is not
        # merely useless — httpx rejects it as an illegal header value, so the
        # request would fail before it left the process.
        token = settings.token(self.adapter)
        merged = {
            **({"Authorization": f"Bearer {token}"} if token else {}),
            "Content-Type": "application/json",
            **(headers or {}),
        }

        call = Call(
            request={
                "method": method,
                "url": url,
                "json": record if record is not None else json,
                "params": params,
            }
        )
        self.calls.append(call)
        started = time.perf_counter()

        try:
            async with httpx.AsyncClient(timeout=settings.http_timeout_seconds) as client:
                response = await client.request(
                    method, url, json=json, content=content, params=params, headers=merged
                )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            call.latency_ms = int((time.perf_counter() - started) * 1000)
            call.response_body = {"transport_error": str(exc)}
            error = AdapterError(ErrorClass.RETRYABLE, f"{type(exc).__name__}: {exc}")
            error.calls = self.calls
            raise error from exc

        call.latency_ms = int((time.perf_counter() - started) * 1000)
        call.response_status = response.status_code

        # Counted here rather than in each adapter, for the same reason the
        # ledger lookup lives in the worker: a quota that only gets debited when
        # the author remembers to debit it is not a quota. A rejected call still
        # counts — being rate limited does not refund the request.
        budget.record(self.adapter)

        try:
            body = response.json()
        except ValueError:
            body = {"raw": response.text[:2000]}
        call.response_body = body

        try:
            _classify_status(response)
            if self.body_classifier:
                self.body_classifier(response.status_code, body)
        except AdapterError as exc:
            # Carry the exchange out with the error so the failed attempt is
            # inspectable — "what exactly did we send Monday when it 400'd"
            # has to be answerable without redeploying with more logging.
            exc.calls = self.calls
            raise

        return body


def _classify_status(response: httpx.Response) -> None:
    status = response.status_code
    if status < 400:
        return

    if status == 429:
        raise AdapterError(
            ErrorClass.RATE_LIMITED,
            "rate limited by vendor",
            retry_after=_retry_after(response),
            status=status,
        )
    if status in (401, 403):
        # Distinct from `terminal`: a bad token is an ops problem, not a data
        # problem, and it should page someone rather than sit in a DLQ.
        raise AdapterError(ErrorClass.AUTH, f"HTTP {status}: {response.text[:300]}", status=status)
    if status >= 500:
        raise AdapterError(
            ErrorClass.RETRYABLE, f"HTTP {status}: {response.text[:300]}", status=status
        )
    raise AdapterError(ErrorClass.TERMINAL, f"HTTP {status}: {response.text[:300]}", status=status)


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None
