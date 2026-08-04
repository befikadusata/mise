from __future__ import annotations

import hashlib
import hmac
import json
import time

import pytest
from fastapi import HTTPException

from app.redaction import dump, scrub
from app.webhooks import verify_signature

SECRET = "test-secret"


def _sign(body: bytes, timestamp: str | None = None) -> tuple[str, str]:
    timestamp = timestamp or str(int(time.time()))
    signature = hmac.new(
        SECRET.encode(), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()
    return f"sha256={signature}", timestamp


def test_valid_signature_accepted():
    body = json.dumps({"client_name": "X"}).encode()
    signature, timestamp = _sign(body)
    verify_signature(body, signature, timestamp)  # does not raise


def test_tampered_body_rejected():
    signature, timestamp = _sign(b'{"amount": 1}')
    with pytest.raises(HTTPException) as exc:
        verify_signature(b'{"amount": 999}', signature, timestamp)
    assert exc.value.status_code == 401


def test_replayed_request_rejected():
    """A captured request must not be replayable tomorrow."""
    body = b"{}"
    signature, _ = _sign(body, timestamp="1000000000")
    with pytest.raises(HTTPException, match="outside"):
        verify_signature(body, signature, "1000000000")


def test_missing_headers_rejected():
    with pytest.raises(HTTPException, match="missing signature"):
        verify_signature(b"{}", None, None)


def test_malformed_timestamp_rejected():
    with pytest.raises(HTTPException, match="malformed"):
        verify_signature(b"{}", "sha256=abc", "not-a-number")


# ------------------------------------------------------------------ redaction


def test_sensitive_keys_are_redacted_at_any_depth():
    payload = {
        "headers": {"Authorization": "Bearer sk-live-123"},
        "nested": [{"api_key": "secret-value"}],
        "safe": "keep me",
    }
    assert scrub(payload) == {
        "headers": {"Authorization": "***"},
        "nested": [{"api_key": "***"}],
        "safe": "keep me",
    }


def test_secret_values_are_scrubbed_even_under_innocent_keys():
    """The interesting failure is a token turning up somewhere nobody predicted."""
    text = dump({"note": f"callback used {SECRET} to sign"})
    assert SECRET not in text
    assert "***" in text


def test_oversized_payloads_are_truncated():
    text = dump({"blob": "x" * 40_000})
    assert len(text.encode()) < 20_000
    assert text.endswith("[truncated]")
