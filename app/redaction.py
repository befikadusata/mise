"""Secret redaction for anything written to `step_attempts`.

Allowlist-shaped: we redact by matching key names against a denylist *and* by
scrubbing known secret values out of serialised text, because the interesting
failure is a token that arrived somewhere nobody predicted.

The point of this module is that redaction happens on write, in one place —
not by remembering not to log tokens at each call site.
"""

from __future__ import annotations

import json

from .config import get_settings

MAX_BYTES = 16 * 1024  # step_attempts.response_json is truncated at 16 KB

_SENSITIVE_KEYS = {
    "authorization",
    "token",
    "access_token",
    "refresh_token",
    "api_key",
    "apikey",
    "x-api-key",
    "secret",
    "client_secret",
    "password",
    "signature",
    "bot_token",
}

REDACTED = "***"


def _secret_values() -> list[str]:
    s = get_settings()
    values = [
        s.webhook_secret,
        s.monday_token,
        s.slack_token,
        s.drive_token,
        s.telegram_bot_token,
    ]
    # Short values would cause false-positive scrubbing of ordinary text.
    return [v for v in values if v and len(v) >= 8]


def scrub(value):
    """Recursively redact sensitive keys anywhere in a structure."""
    if isinstance(value, dict):
        return {
            k: (REDACTED if k.lower() in _SENSITIVE_KEYS else scrub(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [scrub(v) for v in value]
    return value


def dump(value) -> str | None:
    """Redact, serialise, truncate. The only way attempt payloads reach the DB."""
    if value is None:
        return None

    text = json.dumps(scrub(value), default=str)

    for secret in _secret_values():
        text = text.replace(secret, REDACTED)

    if len(text.encode("utf-8")) > MAX_BYTES:
        text = text.encode("utf-8")[:MAX_BYTES].decode("utf-8", "ignore")
        text += "…[truncated]"
    return text
