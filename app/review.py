"""The human gate on client-facing copy.

Nothing generated here reaches a client without a person clicking approve. That
is a deliberate default rather than a technical limit — whether the gate stays
permanent is an open question for RMG (docs/01-problem-and-scope.md), and the
right starting position for copy that goes out under their name is "on".

`reviewed_by` is a name typed by whoever acted, never 'system'. There is no
authentication in v1, so this is an audit note rather than an identity claim,
and it is recorded as exactly that.
"""

from __future__ import annotations

from . import db
from .ids import now_iso

APPROVE = "approve"
REJECT = "reject"
SAVE = "save"

#: Statuses a review action may act on. An approved report is finished; editing
#: it further would change copy that has already been signed off.
_OPEN = ("needs_review", "flagged", "rejected", "draft")


class ReviewError(Exception):
    """The action does not apply to this report in its current state."""


def act(report_id: str, action: str, *, text: str | None = None, reviewer: str = "") -> dict:
    report = db.query_one("SELECT * FROM reports WHERE id = ?", (report_id,))
    if not report:
        raise ReviewError("no such report")
    if action not in (APPROVE, REJECT, SAVE):
        raise ReviewError(f"unknown action '{action}'")
    if report["status"] not in _OPEN:
        raise ReviewError(
            f"this report is {report['status']} — nothing to review"
        )
    if not report["output_text"]:
        raise ReviewError("this report has no draft yet")

    # Stored separately from `output_text`, always. The distance between the two
    # is the quality signal; overwriting the draft with the edit would throw
    # away the only honest measure of how good the generated copy actually was.
    edited = text if text is not None and text.strip() != (report["output_text"] or "").strip() else None

    status = {APPROVE: "approved", REJECT: "rejected", SAVE: report["status"]}[action]
    reviewed = action in (APPROVE, REJECT)

    db.execute(
        """
        UPDATE reports
           SET status = ?,
               edited_text = COALESCE(?, edited_text),
               reviewed_by = CASE WHEN ? THEN ? ELSE reviewed_by END,
               reviewed_at = CASE WHEN ? THEN ? ELSE reviewed_at END,
               updated_at = ?
         WHERE id = ?
        """,
        (
            status,
            edited,
            reviewed,
            (reviewer or "operator").strip()[:120],
            reviewed,
            now_iso(),
            now_iso(),
            report_id,
        ),
    )
    return {"report_id": report_id, "status": status, "edited": edited is not None}
