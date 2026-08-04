"""The LLM adapter: one action, three drivers, one request shape between two.

`mock` and `openai_compatible` speak the *same* protocol at different base URLs
— the bundled mock model and Groq's free tier are the same code path, exactly as
MOCK_MODE works for Monday and Slack (ADR-0002). `ollama` is the one genuinely
different wire format, and it is thirty lines.

What this adapter deliberately does not have: tools, retrieval, function
calling, or a loop. It makes one bounded request with a closed set of numbers in
it and returns text. The work is *constrained generation from validated inputs*,
and the failure mode of getting it wrong is a false claim in front of a paying
client — agentic patterns earn their complexity when a task is open-ended and
errors are cheap, and neither is true here (docs/06-ai-features.md).

The result carries no `remote_id`, so nothing is written to the idempotency
ledger and a replay genuinely re-drafts. That is the right call for this action
specifically: regenerating a draft is cheap, reversible, and often the whole
point of pressing replay — unlike re-provisioning a client board.
"""

from __future__ import annotations

from .. import budget, prompts
from ..config import get_settings
from .base import AdapterError, ErrorClass, Result, VendorClient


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

    if driver == "ollama":
        text, tokens = await _ollama(client, messages, settings)
    elif driver in ("mock", "openai_compatible"):
        text, tokens = await _openai_compatible(client, messages, settings)
    else:
        raise AdapterError(
            ErrorClass.TERMINAL,
            f"unknown LLM driver '{driver}' (have: mock, ollama, openai_compatible)",
        )

    if not text.strip():
        # Retryable rather than terminal: an empty completion is a bad roll of
        # the dice, not a bad request.
        error = AdapterError(ErrorClass.RETRYABLE, "model returned an empty response")
        error.calls = client.calls
        raise error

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
        },
        calls=client.calls,
    )


async def _openai_compatible(client: VendorClient, messages: dict, settings) -> tuple[str, int]:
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
            "max_tokens": settings.llm_max_tokens,
            "temperature": settings.llm_temperature,
        },
    )
    choices = body.get("choices") or []
    if not choices:
        raise AdapterError(ErrorClass.RETRYABLE, "response contained no choices")
    text = (choices[0].get("message") or {}).get("content") or ""
    return text, int((body.get("usage") or {}).get("total_tokens") or 0)


async def _ollama(client: VendorClient, messages: dict, settings) -> tuple[str, int]:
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
                "num_predict": settings.llm_max_tokens,
                "temperature": settings.llm_temperature,
            },
        },
    )
    text = (body.get("message") or {}).get("content") or ""
    tokens = int(body.get("prompt_eval_count") or 0) + int(body.get("eval_count") or 0)
    return text, tokens


ACTIONS = {"generate": generate}
