"""Adapters with no vendor behind them: `email` and `documents`.

Both write to Mise's own database rather than calling out. That is a scope
decision, not a stub — the welcome sequence and the document checklist are
*state* the agency owns, and v1 deliberately does not take on an ESP
integration (docs/01-problem-and-scope.md).

They implement the same interface as the HTTP adapters, so the orchestrator has
no idea they are different.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .. import db
from ..config import get_agency_config
from ..ids import now_iso, ulid
from .base import AdapterError, ErrorClass, Result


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


EMAIL_ACTIONS = {"schedule_sequence": schedule_sequence}
DOCUMENT_ACTIONS = {"open_collection": open_collection}
