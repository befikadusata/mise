"""Milestone 6: the shape the hosted demo runs in.

Two things are being held up here, and neither is about hosting for its own
sake:

* **The single-container shape changes no adapter code.** Embedding the mock
  vendor server in this process moves a base URL and nothing else — if that
  ever stops being true, the hosted demo stops proving anything about the real
  code path (ADR-0002, ADR-0008).
* **A free tier that throttles produces an honest, labelled report** rather
  than a dead letter or a spinner. The fallback's decision rule is the part
  worth testing: falling back too eagerly wastes a working model, and falling
  back too late means a reviewer sees nothing.
"""

from __future__ import annotations

import pytest

from app import drafting, prompts, validation
from app.adapters import StepContext
from app.adapters.base import AdapterError, ErrorClass
from app.adapters.llm import _fallback_reason
from app.config import MOCK_MOUNT, get_settings

# ------------------------------------------------------- the container shape


@pytest.fixture
def hosted(monkeypatch):
    """Settings as they are on Render: one container, mock mounted in-process."""
    settings = get_settings()
    monkeypatch.setattr(settings, "mock_embedded", True)
    monkeypatch.setattr(settings, "port", 10000)
    return settings


def test_embedding_the_mock_only_moves_a_base_url(hosted):
    """The adapters' request paths have to be byte-identical either way.

    This is the whole claim of the hosted deployment: it exercises the same
    code as the local one. If the path changed, it wouldn't.
    """
    separate = get_settings()
    assert hosted.endpoint("monday").endswith("/monday")
    assert hosted.endpoint("drive").endswith("/drive")
    assert hosted.endpoint("llm").endswith("/llm/v1")

    assert hosted.mock_root == f"http://127.0.0.1:10000{MOCK_MOUNT}"
    assert separate.endpoint("slack") == f"{separate.mock_root}/slack"


def test_the_loopback_port_follows_the_one_the_platform_assigned(hosted, monkeypatch):
    """Render picks the port. A hardcoded 8080 would make every vendor call in
    the hosted demo fail with connection refused."""
    monkeypatch.setattr(hosted, "port", 12345)
    assert "127.0.0.1:12345" in hosted.endpoint("monday")


def test_the_external_url_wins_over_the_configured_one(monkeypatch):
    """Alert deep-links have to point at the deployment, not at localhost."""
    settings = get_settings()
    monkeypatch.setattr(settings, "render_external_url", "https://mise.onrender.com/")
    assert settings.base_url == "https://mise.onrender.com"

    monkeypatch.setattr(settings, "render_external_url", "")
    assert settings.base_url == settings.public_base_url.rstrip("/")


# ------------------------------------------------------------- the fallback


def _ctx(attempt: int = 0, max_attempts: int = 3) -> StepContext:
    return StepContext(
        run_id="r", step_id="s", step_key="draft", payload={},
        attempt=attempt, max_attempts=max_attempts,
    )


@pytest.fixture
def groq(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_driver", "openai_compatible")
    monkeypatch.setattr(settings, "llm_fallback_enabled", True)
    monkeypatch.setattr(settings, "llm_fallback_after_seconds", 30.0)
    return settings


def test_a_transient_failure_retries_before_it_degrades(groq):
    """A real model on attempt two beats a template on attempt one."""
    error = AdapterError(ErrorClass.RETRYABLE, "HTTP 502")
    assert _fallback_reason(error, "openai_compatible", _ctx(attempt=0), groq) is None
    assert _fallback_reason(error, "openai_compatible", _ctx(attempt=2), groq) is not None


def test_a_short_rate_limit_is_waited_out_rather_than_degraded(groq):
    """Four seconds is worth waiting for. Two minutes, with someone watching a
    page, is not — and a rate limit never consumes an attempt, so waiting for
    attempts to run out would mean waiting through twenty deferrals."""
    short = AdapterError(ErrorClass.RATE_LIMITED, "slow down", retry_after=4)
    assert _fallback_reason(short, "openai_compatible", _ctx(), groq) is None

    long = AdapterError(ErrorClass.RATE_LIMITED, "slow down", retry_after=120)
    assert "wait 120s" in _fallback_reason(long, "openai_compatible", _ctx(), groq)

    silent = AdapterError(ErrorClass.RATE_LIMITED, "slow down")
    assert "no retry window" in _fallback_reason(silent, "openai_compatible", _ctx(), groq)


def test_a_bad_request_is_never_papered_over(groq):
    """A terminal error is a bug to fix. Answering it with a template would
    delete the signal that says so."""
    error = AdapterError(ErrorClass.TERMINAL, "model 'qwen3:4b' not found")
    assert _fallback_reason(error, "openai_compatible", _ctx(attempt=2), groq) is None


def test_the_offline_drafter_never_falls_back_to_itself(groq, monkeypatch):
    """Otherwise the local failure demos would quietly start passing."""
    monkeypatch.setattr(groq, "llm_driver", "mock")
    error = AdapterError(ErrorClass.RETRYABLE, "HTTP 500")
    assert _fallback_reason(error, "mock", _ctx(attempt=2), groq) is None


def test_a_rejected_key_degrades_immediately(groq):
    """`auth` is terminal by classification, so it never gets a second attempt.

    Waiting for `final_attempt` here would mean never falling back at all — the
    step dead-letters on attempt one. This is also the failure most likely to be
    quietly sitting on a demo link months after anyone last looked at it.
    """
    error = AdapterError(ErrorClass.AUTH, "HTTP 401: Invalid API Key")
    assert "credentials" in _fallback_reason(error, "openai_compatible", _ctx(attempt=0), groq)


def test_the_fallback_can_be_switched_off(groq, monkeypatch):
    """Someone who would rather see a dead letter than a template gets to."""
    monkeypatch.setattr(groq, "llm_fallback_enabled", False)
    error = AdapterError(ErrorClass.AUTH, "HTTP 401")
    assert _fallback_reason(error, "openai_compatible", _ctx(attempt=2), groq) is None


# ------------------------------------------------- what the fallback produces


def test_a_degraded_draft_still_has_to_pass_validation():
    """The fallback is not exempt from the check — that is the point of it.

    Its prose is worse than a model's. The guarantee a client cares about, that
    no number was invented, is exactly the same.
    """
    metrics = [
        ("gbp_views", "Google Business Profile views", 9400, None),
        ("gbp_direction_requests", "Direction requests", 612, None),
        ("instagram_reach", "Instagram accounts reached", 14200, None),
        ("instagram_followers_gained", "New Instagram followers", 318, None),
        ("new_reviews", "New Google reviews", 27, None),
        ("average_rating", "Average review rating", 4.6, "stars"),
        ("website_sessions", "Website sessions", 3180, None),
        ("email_open_rate", "Email open rate", 38.2, "%"),
    ]
    supplied = [
        {
            "key": key,
            "label": label,
            "value": float(value),
            "unit": unit,
            "display": prompts.display_value(value, unit),
        }
        for key, label, value, unit in metrics
    ]
    text = drafting.compose(drafting.pairs_from_metrics(supplied))

    result = validation.check(text, supplied, banned_phrases=["industry average"])
    assert result["ok"], result["flags"]
