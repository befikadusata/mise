"""What to do with a classified failure.

The decision is made from the error's *class*, never from the mere fact that an
exception happened. Retrying a 400 forever is a bug that looks like resilience:
the payload will not become valid on its own, so the only thing the retries buy
is a slower path to the same dead letter and a lot of wasted quota.

| Class          | Decision                                                     |
|----------------|--------------------------------------------------------------|
| `retryable`    | Exponential backoff with jitter, up to `max_attempts`        |
| `rate_limited` | Wait the interval the vendor named; does not consume attempt |
| `terminal`     | Straight to the dead-letter queue                            |
| `auth`         | Dead letter, and alerted separately — a bad token is an ops  |
|                | problem, not a data problem                                  |

See docs/05-reliability.md#retry-policy.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

from .adapters.base import ErrorClass
from .config import get_settings

RETRY = "retry"
DEAD_LETTER = "dead_letter"

_JITTER = 0.25


@dataclass(frozen=True)
class Decision:
    """What the worker should do next with a failed step."""

    action: str
    delay_seconds: float = 0.0
    #: A rate limit is the vendor's state, not the step's fault. Charging an
    #: attempt for it would burn a step's whole budget during one busy minute.
    consumes_attempt: bool = True
    reason: str = ""


def backoff_seconds(attempt: int, retry_after: float | None = None) -> float:
    """`min(base * 2^attempt, max)`, jittered — or the vendor's own number."""
    settings = get_settings()

    if retry_after is not None:
        # Honour what the API asked for; it knows when its window resets and we
        # do not. Jitter is applied *upward only* so we never come back earlier
        # than we were told to — but six steps told "retry in 5s" must not all
        # return at exactly 5s and re-trip the same limit.
        jittered = retry_after * (1 + random.random() * _JITTER)
        return min(max(jittered, 0.0), settings.retry_max_seconds)

    delay = min(settings.retry_base_seconds * (2**attempt), settings.retry_max_seconds)
    # Clamped *after* jitter, so the ceiling is a real ceiling: applying ±25% to
    # an already-capped delay would let it reach 375s while the config says 300.
    return min(max(0.0, delay * (1 + random.uniform(-_JITTER, _JITTER))), settings.retry_max_seconds)


def decide(
    error_class: str,
    *,
    attempt: int,
    max_attempts: int,
    retry_after: float | None = None,
    deferrals: int = 0,
) -> Decision:
    """Classify a failure into "try again later" or "a human needs to look".

    `attempt` is the 0-based number of the attempt that just failed.
    """
    settings = get_settings()

    if error_class in (ErrorClass.TERMINAL, ErrorClass.AUTH):
        return Decision(DEAD_LETTER, reason=f"{error_class} failures are never retried")

    if error_class == ErrorClass.RATE_LIMITED:
        if deferrals >= settings.retry_max_rate_limit_deferrals:
            return Decision(
                DEAD_LETTER,
                reason=f"still rate limited after {deferrals} deferrals",
            )
        return Decision(
            RETRY,
            delay_seconds=backoff_seconds(deferrals, retry_after),
            consumes_attempt=False,
            reason="vendor rate limit",
        )

    # `retryable` and anything unrecognised. Treating an unknown class as
    # retryable is the safe default: the attempt ceiling still bounds it.
    if attempt + 1 >= max_attempts:
        return Decision(DEAD_LETTER, reason=f"exhausted {max_attempts} attempts")

    return Decision(
        RETRY,
        delay_seconds=backoff_seconds(attempt),
        reason=f"transient failure, attempt {attempt + 2} of {max_attempts}",
    )
