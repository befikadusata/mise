"""The LLM adapter: two actions, three drivers, one request shape between two.

`mock` and `openai_compatible` speak the *same* protocol at different base URLs
— the bundled mock model and Groq's free tier are the same code path, exactly as
MOCK_MODE works for Monday and Slack (ADR-0002). `ollama` is the one genuinely
different wire format, and it is thirty lines.

Two actions: `generate` drafts a monthly recap from validated metrics, `check`
classifies one uploaded document for the reviewer's triage hint. They differ in
what they do when the provider is down — see `check` — and in nothing else.

What this adapter deliberately does not have: tools, retrieval, function
calling, or a loop. Each action makes one bounded request over a closed set of
inputs and returns text. The work is *constrained generation from validated inputs*,
and the failure mode of getting it wrong is a false claim in front of a paying
client — agentic patterns earn their complexity when a task is open-ended and
errors are cheap, and neither is true here (docs/06-ai-features.md).

The result carries no `remote_id`, so nothing is written to the idempotency
ledger and a replay genuinely re-drafts. That is the right call for this action
specifically: regenerating a draft is cheap, reversible, and often the whole
point of pressing replay — unlike re-provisioning a client board.
"""

from __future__ import annotations

import logging

from .. import budget, drafting, notify, prompts
from ..config import get_settings
from .base import AdapterError, ErrorClass, Result, VendorClient

log = logging.getLogger("mise.llm")

# Not a driver anyone selects — the name that ends up on a report when the
# selected one could not serve it. It is visible on the review page for the
# same reason it is stored: a reader has to be able to tell which reports came
# from a model and which came from a template.
FALLBACK_DRIVER = "offline_drafter"


def _classify_body(status: int, body) -> None:
    """Both protocols can report a failure inside a 200 the same way Monday and
    Slack do — Ollama returns `{"error": "model 'x' not found"}`."""
    if not isinstance(body, dict):
        return
    error = body.get("error")
    if not error:
        return
    message = error.get("message", str(error)) if isinstance(error, dict) else str(error)

    # A model that is not pulled yet is an ops problem, not a data problem, and
    # retrying it five times will not pull it.
    raise AdapterError(ErrorClass.TERMINAL, f"llm: {message}", status=status)


async def generate(inputs: dict, ctx) -> Result:
    """Render the locked prompt, call the model, account for the tokens."""
    settings = get_settings()
    prompt = prompts.get(inputs["prompt_version"])
    metrics = inputs["metrics"]

    messages = prompt.render(
        client_name=inputs["client_name"],
        period_label=prompts.period_label(inputs["period"]),
        metrics=prompts.metric_lines(metrics),
    )

    client = VendorClient(adapter="llm", body_classifier=_classify_body)
    driver = settings.llm_driver

    try:
        text, tokens = await _dispatch(client, messages, settings)
        if not text.strip():
            # Retryable rather than terminal: an empty completion is a bad roll
            # of the dice, not a bad request.
            raise AdapterError(ErrorClass.RETRYABLE, "model returned an empty response")
    except AdapterError as exc:
        exc.calls = exc.calls or client.calls
        reason = _fallback_reason(exc, driver, ctx, settings)
        if reason is None:
            raise
        return await _fall_back(inputs, prompt, metrics, reason, client)

    # Counted after the fact because the token cost is only known from the
    # response. The *reservation* happens before the call, in budget.py, off the
    # trailing minute — which is what stops a batch of reports fanning out into
    # a 429 halfway through.
    budget.record("llm", calls=0, tokens=tokens)

    return Result(
        output={
            "text": text.strip(),
            "driver": driver,
            "model": settings.llm_model,
            "prompt_version": prompt.version,
            "tokens": tokens,
            # Always present, empty on the good path: the review gate stores it
            # unconditionally, and a key that only sometimes exists is a
            # template expression that only sometimes renders.
            "fallback_reason": "",
        },
        calls=client.calls,
    )


def _dispatch(client: VendorClient, messages: dict, settings, *, max_tokens: int | None = None):
    """Pick the wire format. Two of the three drivers share one."""
    driver = settings.llm_driver
    limit = max_tokens or settings.llm_max_tokens

    if driver == "ollama":
        return _ollama(client, messages, settings, limit)
    if driver in ("mock", "openai_compatible"):
        return _openai_compatible(client, messages, settings, limit)
    raise AdapterError(
        ErrorClass.TERMINAL,
        f"unknown LLM driver '{driver}' (have: mock, ollama, openai_compatible)",
    )


# --------------------------------------------------------------------- check


async def check(inputs: dict, ctx) -> Result:
    """One bounded classification call, for the document verification assist.

    Deliberately *not* `generate` with different inputs, and deliberately
    without the offline fallback. The fallback works for a recap because the
    offline drafter restates numbers it was handed — the guarantee the reader
    cares about survives, and only the prose gets worse. There is no equivalent
    here: nothing can tell you whether a W-4 is signed without looking at it,
    and a template that answered anyway would be inventing the one fact the
    reviewer is relying on. When the provider cannot serve, the caller records
    that no check ran (app/verification.py) and the reviewer reads the document
    the way they did before this feature existed.
    """
    settings = get_settings()
    prompt = prompts.get(inputs["prompt_version"])
    messages = prompt.render(**inputs["fields"])

    client = VendorClient(adapter="llm", body_classifier=_classify_body)
    text, tokens = await _dispatch(
        client, messages, settings, max_tokens=inputs.get("max_tokens")
    )
    if not text.strip():
        raise AdapterError(ErrorClass.RETRYABLE, "model returned an empty response")

    budget.record("llm", calls=0, tokens=tokens)

    return Result(
        output={
            "text": text.strip(),
            "driver": settings.llm_driver,
            "model": settings.llm_model,
            "prompt_version": prompt.version,
            "tokens": tokens,
        },
        calls=client.calls,
    )


# ------------------------------------------------------------------ fallback


def _fallback_reason(exc: AdapterError, driver: str, ctx, settings) -> str | None:
    """Why this failure should degrade to an offline draft — or None to raise.

    The bar is "the provider cannot serve us", not "something went wrong". A
    malformed request or an unpulled model is a bug to fix, and papering over it
    with a template would delete the signal that says so.
    """
    if not settings.llm_fallback_enabled or driver == "mock":
        # Falling back *from* the offline drafter to the offline drafter would
        # turn the local failure demos into successes.
        return None
    if exc.error_class not in (ErrorClass.RATE_LIMITED, ErrorClass.RETRYABLE, ErrorClass.AUTH):
        return None

    # Each class reaches the fallback at a different moment, because each one
    # spends attempts differently. Getting this wrong in either direction is a
    # real cost: too eager throws away a working model, too late leaves someone
    # looking at a dead letter.

    if exc.error_class == ErrorClass.AUTH:
        # A rejected key is never retried — it is terminal by classification —
        # so there is no later attempt to wait for. It is also the failure most
        # likely to be sitting there on a demo link months after anyone looked,
        # which is precisely the case this exists for.
        return f"{driver} rejected our credentials (HTTP {exc.status or 401})"

    if exc.error_class == ErrorClass.RATE_LIMITED:
        # A rate limit doesn't spend an attempt either, so waiting for attempts
        # to run out would mean waiting through twenty deferrals. Trust the
        # vendor's own number instead: four seconds is worth waiting for a real
        # model, two minutes is not, and no number at all means it won't say.
        wait = exc.retry_after
        if wait is not None and wait <= settings.llm_fallback_after_seconds:
            return None
        told = f"asked us to wait {wait:.0f}s" if wait is not None else "gave no retry window"
        return f"{driver} rate-limited and {told}"

    # Retryable: there are attempts left and the real model is the better
    # output, so spend them first.
    if not ctx.final_attempt:
        return None
    # Clipped, because this ends up in a sentence on the review page. The whole
    # exchange is on the run page, which is where someone goes to read it.
    return f"{driver} unavailable after {ctx.max_attempts} attempts: {exc.message[:120]}"


async def _fall_back(inputs: dict, prompt, metrics: list[dict], reason: str, client) -> Result:
    """Draft from the supplied numbers locally, and say so everywhere.

    Three things make this a degradation rather than a lie: the text is
    labelled `offline_drafter` on the review page, it goes through the same
    validation as a model's output rather than around it, and an alert fires so
    the provider gets fixed instead of quietly staying broken.
    """
    log.warning("llm fallback engaged for %s: %s", inputs.get("client_name") or "?", reason)
    await notify.degraded(client_name=inputs.get("client_name", ""), reason=reason)

    return Result(
        output={
            "text": drafting.compose(drafting.pairs_from_metrics(metrics)),
            "driver": FALLBACK_DRIVER,
            "model": "template",
            "prompt_version": prompt.version,
            "tokens": 0,
            "fallback_reason": reason,
        },
        # The failed exchanges still ride along: the attempt inspector has to
        # show what the provider actually said, or "why is this a template?"
        # has no answer.
        calls=client.calls,
    )


async def _openai_compatible(
    client: VendorClient, messages: dict, settings, max_tokens: int
) -> tuple[str, int]:
    """Groq's free tier, the bundled mock model, and anything else OpenAI-shaped."""
    body = await client.request(
        "POST",
        "/chat/completions",
        json={
            "model": settings.llm_model,
            "messages": [
                {"role": "system", "content": messages["system"]},
                {"role": "user", "content": messages["user"]},
            ],
            "max_tokens": max_tokens,
            "temperature": settings.llm_temperature,
        },
    )
    choices = body.get("choices") or []
    if not choices:
        raise AdapterError(ErrorClass.RETRYABLE, "response contained no choices")
    text = (choices[0].get("message") or {}).get("content") or ""
    return text, int((body.get("usage") or {}).get("total_tokens") or 0)


async def _ollama(
    client: VendorClient, messages: dict, settings, max_tokens: int
) -> tuple[str, int]:
    """A real model on the reviewer's own machine: $0, offline, no account."""
    body = await client.request(
        "POST",
        "/api/chat",
        json={
            "model": settings.llm_model,
            "messages": [
                {"role": "system", "content": messages["system"]},
                {"role": "user", "content": messages["user"]},
            ],
            # Ollama streams by default, and a streamed body arrives as
            # newline-delimited JSON that `response.json()` cannot parse.
            "stream": False,
            "options": {
                "num_predict": max_tokens,
                "temperature": settings.llm_temperature,
            },
        },
    )
    text = (body.get("message") or {}).get("content") or ""
    tokens = int(body.get("prompt_eval_count") or 0) + int(body.get("eval_count") or 0)
    return text, tokens


ACTIONS = {"generate": generate, "check": check}
