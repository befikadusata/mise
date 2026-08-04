"""Operator alerting.

Telegram rather than Slack, deliberately: alerting has to work for anyone who
clones this repo, and a Telegram bot token takes sixty seconds to obtain against
a Slack workspace plus an app install and a review
(docs/adr/0007-open-source-stack.md). Slack is still where the *provisioning*
happens — it just isn't where the pager lives.

With no token configured the driver falls back to logging, so the failure demo
runs on a clean clone with zero credentials. The durable record of a failure is
the `dead_letters` row either way; an alert is a notification, not storage.
"""

from __future__ import annotations

import logging
import time

import httpx

from .config import get_settings

log = logging.getLogger("mise.notify")

# key -> monotonic timestamp of the last send. In-process because there is one
# process; the cooldown resets on restart, which is the harmless direction to
# fail (you get one extra alert, not silence).
_last_sent: dict[str, float] = {}


def reset_cooldowns() -> None:
    _last_sent.clear()


def _suppressed(key: str) -> bool:
    """True when this exact alert fired recently.

    Deduplicated per (run_id, step_id, error_class): during an incident every
    run fails the same way, and an alerting system that floods is one people
    mute — which turns the next real alert into silence.
    """
    cooldown = get_settings().notify_cooldown_seconds
    now = time.monotonic()
    last = _last_sent.get(key)
    if last is not None and now - last < cooldown:
        return True
    _last_sent[key] = now
    return False


def _compose(
    *, subject: str, run_id: str, step_key: str, error_class: str, message: str
) -> str:
    url = f"{get_settings().base_url}/api/runs/{run_id}"
    urgency = "AUTH FAILURE" if error_class == "auth" else "Step failed"
    return "\n".join(
        [
            f"Mise — {urgency}",
            f"Client: {subject or '(unknown)'}",
            f"Step:   {step_key}",
            f"Class:  {error_class}",
            f"Error:  {message[:300]}",
            "",
            url,
        ]
    )


async def alert(
    *,
    run_id: str,
    step_id: str,
    step_key: str,
    subject: str,
    error_class: str,
    message: str,
) -> str:
    """Send an operator alert. Returns the driver that handled it.

    Never raises: an alerting failure must not take down the worker that was
    trying to report a problem.
    """
    key = f"{run_id}:{step_id}:{error_class}"
    if _suppressed(key):
        return "suppressed"

    return await _deliver(
        _compose(
            subject=subject,
            run_id=run_id,
            step_key=step_key,
            error_class=error_class,
            message=message,
        )
    )


async def degraded(*, client_name: str, reason: str) -> str:
    """A step succeeded, but not the way it was supposed to.

    The `llm` fallback produces a usable report, so nothing dead-letters and
    nothing turns red — which is exactly why this exists. A provider whose key
    has expired would otherwise be invisible behind a stream of perfectly
    acceptable offline drafts, and the first person to notice would be whoever
    wondered why the writing got worse.

    Deduplicated on the reason rather than on the run: one broken provider is
    one problem, however many reports run into it.
    """
    if _suppressed(f"degraded:{reason[:80]}"):
        return "suppressed"

    return await _deliver(
        "\n".join(
            [
                "Mise — DEGRADED, drafted offline",
                f"Client: {client_name or '(unknown)'}",
                f"Reason: {reason[:300]}",
                "",
                "The report was written by the offline drafter and is labelled as",
                "such on its review page. Numbers are still validated; the prose is",
                "a template. Fix the provider and regenerate.",
            ]
        )
    )


async def chase(
    *,
    run_id: str,
    subject: str,
    day,
    documents: list[str],
    url: str,
) -> str:
    """The last document reminder, escalated to whoever owns the account.

    Sent to the operator, not the client: by the time a week and a half of
    automated nudges has failed, another automated nudge is not the thing that
    is missing. Someone has to pick up the phone, and they can only do that if
    they know.

    Deduplicated per (run, day) so a replayed run does not re-page anyone.
    """
    if _suppressed(f"chase:{run_id}:{day}"):
        return "suppressed"

    return await _deliver(
        "\n".join(
            [
                f"Mise — documents still outstanding after {day} days",
                f"Subject: {subject or '(unknown)'}",
                f"Waiting on: {', '.join(documents[:8])}",
                "",
                "Automated reminders have run out. This one needs a person.",
                url,
            ]
        )
    )


async def review_ready(
    *,
    report_id: str,
    client_name: str,
    period: str,
    status: str,
    flags: list[str],
) -> str:
    """Tell the account manager a draft is waiting for them.

    Not deduplicated: a report is generated on purpose, by a person or a
    schedule, and each one is a distinct thing to look at. The cooldown exists
    for incidents, where the same failure repeats — that is not this.
    """
    url = f"{get_settings().base_url}/reports/{report_id}"
    headline = "Report ready for review" if status == "needs_review" else "Report FLAGGED"
    lines = [
        f"Mise — {headline}",
        f"Client: {client_name or '(unknown)'}",
        f"Period: {period}",
    ]
    if flags:
        lines.append(f"Checks: {', '.join(flags)}")
    lines += ["", url]
    return await _deliver("\n".join(lines))


async def _deliver(text: str) -> str:
    """The one place a message actually leaves the process.

    Falls back to the log with no token configured, so every notification path
    works on a clean clone — and never raises, because code that reports
    problems must not become one.
    """
    settings = get_settings()

    if settings.notify_driver == "telegram" and settings.telegram_bot_token and settings.telegram_chat_id:
        try:
            async with httpx.AsyncClient(timeout=settings.http_timeout_seconds) as client:
                response = await client.post(
                    f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                    json={
                        "chat_id": settings.telegram_chat_id,
                        "text": text,
                        # Plain text on purpose: the message interpolates a
                        # client name, and Telegram's markdown parser rejects
                        # unbalanced characters. An alert that 400s because a
                        # restaurant is called "Tony's *Best*" is worse than an
                        # alert without formatting.
                        "disable_web_page_preview": True,
                    },
                )
            if response.status_code < 400:
                return "telegram"
            log.error("telegram alert rejected: %s %s", response.status_code, response.text[:200])
        except Exception as exc:  # noqa: BLE001 - alerting must never crash the worker
            log.error("telegram alert failed: %s", exc)

    log.warning("ALERT (no notifier configured)\n%s", text)
    return "log"
