"""Error classification.

These are the tests that matter most in the adapter layer, because
classification decides whether a failure is retried, deferred, or dead-lettered
— and two of the three vendors report failure with HTTP 200.
"""

from __future__ import annotations

import pytest

from app.adapters import monday, slack
from app.adapters.base import AdapterError, ErrorClass


def _raised(classifier, status, body) -> AdapterError:
    with pytest.raises(AdapterError) as exc:
        classifier(status, body)
    return exc.value


# ------------------------------------------------------------------- monday


def test_monday_graphql_error_arrives_as_http_200():
    """Status-code checking alone would record this as a success."""
    error = _raised(monday._classify_body, 200, {"errors": [{"message": "bad column"}]})
    assert error.error_class == ErrorClass.TERMINAL


def test_monday_complexity_limit_is_rate_limited_with_the_vendors_delay():
    error = _raised(
        monday._classify_body,
        200,
        {
            "errors": [{"message": "Complexity budget exhausted"}],
            "error_code": "ComplexityException",
            "retry_in_seconds": 17,
        },
    )
    assert error.error_class == ErrorClass.RATE_LIMITED
    # Honour the number the API gave us, not a curve we invented.
    assert error.retry_after == 17


def test_monday_success_body_passes():
    monday._classify_body(200, {"data": {"create_item": {"id": "1"}}})


# -------------------------------------------------------------------- slack


def test_slack_failure_arrives_as_http_200():
    error = _raised(slack._classify_body, 200, {"ok": False, "error": "invalid_name"})
    assert error.error_class == ErrorClass.TERMINAL


def test_slack_name_taken_is_not_a_failure():
    """The one genuinely useful idempotency signal any of these vendors gives us."""
    slack._classify_body(200, {"ok": False, "error": "name_taken"})


@pytest.mark.parametrize(
    "error_code,expected",
    [
        ("ratelimited", ErrorClass.RATE_LIMITED),
        ("invalid_auth", ErrorClass.AUTH),
        ("missing_scope", ErrorClass.AUTH),
        ("internal_error", ErrorClass.RETRYABLE),
        ("channel_not_found", ErrorClass.TERMINAL),
    ],
)
def test_slack_error_classification(error_code, expected):
    assert _raised(slack._classify_body, 200, {"ok": False, "error": error_code}).error_class == expected


def test_auth_failures_are_distinct_from_terminal():
    """A bad token is an ops problem, not a data problem — it should page
    someone rather than sit in a dead-letter queue."""
    assert (
        _raised(slack._classify_body, 200, {"ok": False, "error": "token_revoked"}).error_class
        != ErrorClass.TERMINAL
    )


def test_unknown_adapter_and_action_are_terminal():
    from app import adapters

    with pytest.raises(AdapterError) as exc:
        adapters.resolve("salesforce", "create")
    assert exc.value.error_class == ErrorClass.TERMINAL

    with pytest.raises(AdapterError, match="unknown action"):
        adapters.resolve("monday", "delete_everything")
