"""Retry policy.

The decision table is the whole point: "retry harder" must never become the
answer to a validation error, and a rate limit must never burn a step's attempt
budget.
"""

from __future__ import annotations

import pytest

from app import retry
from app.adapters.base import ErrorClass


def test_terminal_goes_straight_to_the_dead_letter_queue():
    decision = retry.decide(ErrorClass.TERMINAL, attempt=0, max_attempts=5)
    assert decision.action == retry.DEAD_LETTER


def test_auth_is_not_retried_either():
    """A revoked token will not un-revoke itself on attempt four."""
    decision = retry.decide(ErrorClass.AUTH, attempt=0, max_attempts=5)
    assert decision.action == retry.DEAD_LETTER


def test_retryable_backs_off_until_the_attempt_ceiling():
    early = retry.decide(ErrorClass.RETRYABLE, attempt=0, max_attempts=5)
    assert early.action == retry.RETRY
    assert early.delay_seconds > 0

    last = retry.decide(ErrorClass.RETRYABLE, attempt=4, max_attempts=5)
    assert last.action == retry.DEAD_LETTER


def test_rate_limit_does_not_consume_an_attempt():
    """A vendor's busy minute is not the step's fault. Charging an attempt for
    it would exhaust a step's whole budget during one throttled period."""
    decision = retry.decide(ErrorClass.RATE_LIMITED, attempt=4, max_attempts=5)
    assert decision.action == retry.RETRY
    assert decision.consumes_attempt is False


def test_rate_limit_still_has_a_ceiling():
    """Otherwise a permanently throttled account defers forever, silently."""
    decision = retry.decide(
        ErrorClass.RATE_LIMITED, attempt=0, max_attempts=5, deferrals=999
    )
    assert decision.action == retry.DEAD_LETTER


def test_an_unrecognised_class_is_treated_as_retryable():
    """Safe default — the attempt ceiling still bounds it."""
    decision = retry.decide("something_new", attempt=0, max_attempts=5)
    assert decision.action == retry.RETRY


# ------------------------------------------------------------------- backoff


def test_backoff_grows_and_is_capped():
    assert retry.backoff_seconds(0) < retry.backoff_seconds(4)
    assert retry.backoff_seconds(50) <= 300


def test_the_vendors_own_delay_wins_over_our_curve():
    """The API knows when its window resets; we are guessing."""
    delay = retry.backoff_seconds(0, retry_after=30)
    assert delay >= 30
    assert delay < 30 * 1.5


def test_jitter_never_returns_earlier_than_the_vendor_asked():
    assert all(retry.backoff_seconds(0, retry_after=10) >= 10 for _ in range(200))


def test_jitter_spreads_simultaneous_retries():
    """Six parallel steps that all hit the limit must not retry in lockstep and
    trip it again — the thundering herd is the failure mode this prevents."""
    delays = {round(retry.backoff_seconds(3), 4) for _ in range(50)}
    assert len(delays) > 40


@pytest.mark.parametrize("attempt", range(6))
def test_backoff_is_never_negative(attempt):
    assert retry.backoff_seconds(attempt) >= 0
