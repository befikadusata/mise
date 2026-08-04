"""Adapters with no vendor behind them: `email` and `documents`.

Both write to Mise's own database rather than calling out. That is a scope
decision, not a stub — the welcome sequence and the document checklist are
*state* the agency owns, and v1 deliberately does not take on an ESP
integration (docs/01-problem-and-scope.md).

They implement the same interface as the HTTP adapters, so the orchestrator has
no idea they are different.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from .. import db, documents, notify
from ..config import get_agency_config, get_settings
from ..ids import now_iso, ulid
from .base import AdapterError, ErrorClass, Result

log = logging.getLogger("mise.adapters.local")


async def schedule_sequence(inputs: dict, ctx) -> Result:
    """Materialise a welcome sequence into concrete send times.

    Resolving the schedule now — rather than storing "sequence: client_welcome"
    and computing send times later — means the run's audit trail shows exactly
    what was promised, even if the sequence definition changes next month.
    """
    sequences = get_agency_config().get("email_sequences", {})
    name = inputs["sequence"]
    if name not in sequences:
        raise AdapterError(ErrorClass.TERMINAL, f"unknown email sequence '{name}'")

    start = datetime.now(timezone.utc)
    scheduled = [
        {
            "template": message["template"],
            "channel": message.get("channel", "email"),
            "send_at": (start + timedelta(days=message["day"]))
            .strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        for message in sequences[name]
    ]

    return Result(
        output={"to": inputs["to"], "sequence": name, "scheduled": scheduled}
    )


async def open_collection(inputs: dict, ctx) -> Result:
    """Open the document checklist for this run.

    Only the documents this client's purchased services actually require — a
    client who didn't buy Google Ads should never be chased for Ads access.
    The reminder that is *not* sent is as much a feature as the one that is.
    """
    checklist = inputs.get("checklist") or []
    if not checklist:
        raise AdapterError(ErrorClass.TERMINAL, "document checklist resolved to empty")

    created: list[str] = []
    with db.transaction() as conn:
        for entry in checklist:
            conn.execute(
                """
                INSERT INTO documents (id, run_id, kind, label, required, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (run_id, kind) DO NOTHING
                """,
                (
                    ulid(),
                    ctx.run_id,
                    entry["kind"],
                    entry.get("label", entry["kind"]),
                    1 if entry.get("required", True) else 0,
                    now_iso(),
                ),
            )
            created.append(entry["kind"])

    return Result(
        output={
            "documents": created,
            "remind_on_days": inputs.get("remind_on_days", []),
        }
    )


async def send_reminder(inputs: dict, ctx) -> Result:
    """Chase whatever is still outstanding — or record that nothing is.

    A reminder is a step, scheduled at intake with `after_days:`, so it inherits
    retry, dead-lettering, alerting and replay from the orchestrator rather than
    from a scheduler nobody wrote (docs/adr/0009-documents-and-scheduled-steps.md).

    The no-op path is the interesting one. When every required document is
    already in, this succeeds having sent nothing, and the run records *that* —
    "we did not chase this client on day 5, because they had already sent
    everything" is a question the timeline can now answer. The alternative,
    skipping the step, would leave no row and no answer.
    """
    pending = documents.outstanding(ctx.run_id)
    day = inputs.get("day")
    tracker = f"{get_settings().base_url}/onboarding/{ctx.run_id}"

    if not pending:
        return Result(
            output={
                "sent": False,
                "day": day,
                "reason": "every required document was already in",
                "outstanding": [],
            }
        )

    documents.record_reminder([doc["id"] for doc in pending])
    labels = [doc["label"] for doc in pending]
    log.info(
        "day %s reminder for run %s — %d document(s) outstanding", day, ctx.run_id, len(pending)
    )

    escalated = ""
    if inputs.get("escalate"):
        # The last chase is not another message to the client — it is the
        # account manager finding out that a week and a half of reminders have
        # not worked, on the channel they already watch for failures.
        escalated = await notify.chase(
            run_id=ctx.run_id,
            subject=inputs.get("subject") or "",
            day=day,
            documents=labels,
            url=tracker,
        )

    return Result(
        output={
            "sent": True,
            "day": day,
            "to": inputs.get("to"),
            "channel": inputs.get("channel", "email"),
            "template": inputs.get("template", "document_nudge"),
            "outstanding": labels,
            "tracker_url": tracker,
            "escalated": escalated,
        }
    )


EMAIL_ACTIONS = {"schedule_sequence": schedule_sequence}
DOCUMENT_ACTIONS = {"open_collection": open_collection, "send_reminder": send_reminder}
