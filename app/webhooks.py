"""Webhook intake.

Two properties matter here and nothing else does:

**Verify before parsing.** The signature is checked against the raw bytes before
they are handed to a JSON parser. Parsing untrusted input you have not
authenticated is backwards.

**Return fast, do no vendor I/O.** Typeform and Google Forms retry on timeout,
so a handler that provisions inline turns one submission into three runs. The
handler writes rows and returns 202; the worker does the work.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time

from fastapi import APIRouter, Header, HTTPException, Request, Response

from . import runs
from .config import get_settings
from .runs import IntakeError
from .workflows import WorkflowError

log = logging.getLogger("mise.webhooks")

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def verify_signature(body: bytes, signature: str | None, timestamp: str | None) -> None:
    settings = get_settings()
    if not settings.webhook_require_signature:
        return

    if not signature or not timestamp:
        raise HTTPException(401, "missing signature or timestamp header")

    try:
        skew = abs(time.time() - int(timestamp))
    except ValueError:
        raise HTTPException(401, "malformed timestamp header") from None

    # A captured request must not be replayable tomorrow.
    if skew > settings.webhook_max_skew_seconds:
        raise HTTPException(401, f"timestamp outside ±{settings.webhook_max_skew_seconds}s window")

    expected = hmac.new(
        settings.webhook_secret.encode(),
        f"{timestamp}.".encode() + body,
        hashlib.sha256,
    ).hexdigest()

    provided = signature.removeprefix("sha256=")

    # Constant time: a fast reject on the first wrong byte leaks the signature.
    if not hmac.compare_digest(expected, provided):
        raise HTTPException(401, "signature mismatch")


@router.post("/intake/{workflow}")
async def intake(
    workflow: str,
    request: Request,
    response: Response,
    x_mise_signature: str | None = Header(default=None),
    x_mise_timestamp: str | None = Header(default=None),
    x_mise_event_id: str | None = Header(default=None),
) -> dict:
    body = await request.body()
    verify_signature(body, x_mise_signature, x_mise_timestamp)

    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(400, "body is not valid JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "body must be a JSON object")

    source = request.headers.get("X-Mise-Source", "webhook")
    event_id = x_mise_event_id or payload.get("event_id") or payload.get("submission_id")

    try:
        run_id, duplicate = runs.create_run(
            workflow, payload, source=source, source_event_id=event_id
        )
    except (IntakeError, WorkflowError) as exc:
        raise HTTPException(400, str(exc)) from exc

    if duplicate:
        # Redelivery is normal, not an error. Same answer, no second run.
        log.info("duplicate delivery for run %s", run_id)
        response.status_code = 200
        return {"run_id": run_id, "status": "duplicate"}

    response.status_code = 202
    return {"run_id": run_id, "status": "accepted"}
