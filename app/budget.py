"""Rate budget accounting.

Monday's limits are two-dimensional — complexity points per minute *and* calls
per day — so a single "requests per second" counter would miss the one that
actually bites. Both are tracked in `rate_budget`, keyed by a window string
whose *shape* encodes its granularity:

    2026-08-04         a day window   (calls)
    2026-08-04T12:34   a minute window (complexity points, tokens)

The point of measuring is to slow down before the vendor makes us. Discovering
the daily limit by getting a 429 halfway through provisioning a client board
leaves that client half-onboarded; deferring the run by a minute does not.

The same table carries LLM token spend in milestone 5, which is why `tokens` is
here and why the limit lookup is per-adapter rather than Monday-specific.
"""

from __future__ import annotations

from . import db
from .config import get_settings
from .ids import now_iso


def _day() -> str:
    return now_iso()[:10]


def _minute() -> str:
    return now_iso()[:16]


def _limits(adapter: str) -> dict | None:
    """Published limits, or None for an adapter we have no hard number for.

    An adapter without limits is never deferred. Inventing a budget we cannot
    justify would produce delays nobody can explain.

    The dimensions differ per vendor and that is the point: Monday's binding
    constraint is calls per day, the LLM's is tokens per minute. A single
    "requests per second" counter would miss both.
    """
    settings = get_settings()
    if adapter == "monday":
        return {
            "daily_calls": settings.monday_daily_call_limit,
            "complexity_per_minute": settings.monday_complexity_per_minute,
        }
    if adapter == "llm":
        return {"tokens_per_minute": settings.llm_tokens_per_minute}
    return None


def record(adapter: str, *, calls: int = 1, complexity: int = 0, tokens: int = 0) -> None:
    """Account for one vendor exchange. Called from the HTTP seam, so no adapter
    can forget to."""
    if calls:
        _increment(adapter, _day(), calls=calls)
    if complexity or tokens:
        _increment(adapter, _minute(), calls=0, complexity=complexity, tokens=tokens)


def _increment(
    adapter: str, window: str, *, calls: int = 0, complexity: int = 0, tokens: int = 0
) -> None:
    db.execute(
        """
        INSERT INTO rate_budget (adapter, window_start, calls, complexity_points, tokens)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (adapter, window_start) DO UPDATE SET
            calls = calls + excluded.calls,
            complexity_points = complexity_points + excluded.complexity_points,
            tokens = tokens + excluded.tokens
        """,
        (adapter, window, calls, complexity, tokens),
    )


def _used(adapter: str, window: str) -> dict:
    row = db.query_one(
        "SELECT calls, complexity_points, tokens FROM rate_budget "
        "WHERE adapter = ? AND window_start = ?",
        (adapter, window),
    )
    if not row:
        return {"calls": 0, "complexity_points": 0, "tokens": 0}
    return dict(row)


def snapshot(adapter: str) -> dict:
    """What the dashboard tile and `/metrics` report."""
    day = _used(adapter, _day())
    minute = _used(adapter, _minute())
    limits = _limits(adapter)

    result = {
        "adapter": adapter,
        "calls_today": day["calls"],
        "complexity_this_minute": minute["complexity_points"],
        "tokens_this_minute": minute["tokens"],
        "daily_call_limit": None,
        "daily_calls_remaining": None,
        "complexity_limit_per_minute": None,
        "complexity_remaining_this_minute": None,
        "token_limit_per_minute": None,
        "tokens_remaining_this_minute": None,
    }
    if limits and limits.get("daily_calls"):
        result["daily_call_limit"] = limits["daily_calls"]
        result["daily_calls_remaining"] = max(0, limits["daily_calls"] - day["calls"])
    if limits and limits.get("complexity_per_minute"):
        result["complexity_limit_per_minute"] = limits["complexity_per_minute"]
        result["complexity_remaining_this_minute"] = max(
            0, limits["complexity_per_minute"] - minute["complexity_points"]
        )
    if limits and limits.get("tokens_per_minute"):
        result["token_limit_per_minute"] = limits["tokens_per_minute"]
        result["tokens_remaining_this_minute"] = max(
            0, limits["tokens_per_minute"] - minute["tokens"]
        )
    return result


def defer_seconds(adapter: str) -> float | None:
    """How long to hold a step back, or None to proceed now.

    Deliberately checked *before* the call rather than reacted to afterwards: a
    scheduled onboarding that completes 20 minutes late is strictly better than
    one that burns the day's remaining quota and blocks every other client.
    """
    limits = _limits(adapter)
    if not limits:
        return None

    settings = get_settings()
    ratio = settings.rate_budget_reserve_ratio

    if daily := limits.get("daily_calls"):
        used = _used(adapter, _day())["calls"]
        if daily - used <= daily * ratio:
            return settings.rate_budget_defer_seconds

    # The other half of Monday's two-dimensional limit, and the one a caller is
    # more likely to hit first: a search-before-create over a large workspace
    # spends complexity points far faster than it spends calls. Measuring it and
    # then only reacting to the 429 would make the module docstring above a
    # claim about one dimension dressed as a claim about two.
    if per_minute := limits.get("complexity_per_minute"):
        used = _used(adapter, _minute())["complexity_points"]
        if per_minute - used <= per_minute * ratio:
            return settings.rate_budget_defer_seconds

    # Tokens are minute-scoped, so the hold only has to outlast the window.
    # Reports queue rather than fan out: a recap that generates a minute late
    # is invisible, a 429 in the middle of a batch is not.
    if per_minute := limits.get("tokens_per_minute"):
        used = _used(adapter, _minute())["tokens"]
        if per_minute - used <= per_minute * ratio:
            return settings.rate_budget_defer_seconds

    return None
