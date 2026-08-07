"""Document collection: what is outstanding, what arrived, and who checked it.

The state machine is small and the reason it exists as a module is that three
callers need to agree on it — the `documents` adapter (opening a collection and
chasing it), the client-facing upload endpoint, and the operator's review
buttons. A status rule implemented three times is three rules.

    pending ──upload──> received ──verify──> verified
       ^                                │
       └──────────── reject ────────────┘

**`rejected` is not terminal.** A W-4 signed on the wrong line is still a form
we need, so it goes back onto the outstanding list and the chase sequence picks
it up again. The alternative — a document that is neither in nor being asked
for — is exactly the silent gap this whole project exists to close.

**`verified_by` is never `system`.** A person's name is required to verify, and
the schema keeps the column ([03](../docs/03-data-model.md#documents)) for the
same reason: an automated check may advise, but the sign-off is a human act.
"""

from __future__ import annotations

import json
import logging

from . import db
from .ids import now_iso

log = logging.getLogger("mise.documents")

# Waiting on the client: never sent, or sent and sent back.
OUTSTANDING = ("pending", "rejected")

# Where an uploaded file lands, in order of preference, falling back to the run's
# root folder. Both workflows declare one of these among their subfolders; a
# deployment that renames them still gets working uploads, just less tidy ones.
_PREFERRED_SUBFOLDERS = ("Signed Documents", "Contracts", "Documents")


class DocumentError(Exception):
    """The transition cannot happen. Always shown to a person, never retried."""


def collection(run_id: str) -> list[dict]:
    return [
        dict(row)
        for row in db.query(
            "SELECT * FROM documents WHERE run_id = ? ORDER BY required DESC, label",
            (run_id,),
        )
    ]


def outstanding(run_id: str, *, required_only: bool = True) -> list[dict]:
    """What we are still waiting for, in the order a chase message should list it."""
    clause = " AND required = 1" if required_only else ""
    placeholders = ", ".join("?" for _ in OUTSTANDING)
    return [
        dict(row)
        for row in db.query(
            f"SELECT * FROM documents WHERE run_id = ? AND status IN ({placeholders})"
            f"{clause} ORDER BY required DESC, label",
            (run_id, *OUTSTANDING),
        )
    ]


def get(document_id: str) -> dict:
    row = db.query_one("SELECT * FROM documents WHERE id = ?", (document_id,))
    if not row:
        raise DocumentError("no such document")
    return dict(row)


# ------------------------------------------------------------------- upload


async def receive(document_id: str, *, filename: str, content: bytes, content_type: str) -> dict:
    """Store an uploaded file in Drive and mark the document received.

    Mise keeps the reference; Drive keeps the file. That is not only a hosting
    constraint — though it is also that, since a free instance has no disk that
    survives a restart — it is where the agency's documents already live, and a
    second copy in an orchestrator's database is a second thing to secure, back
    up, and eventually leak.
    """
    # Imported here rather than at module scope: the `documents` adapter reaches
    # back into this module for the chase list, and a top-level import would
    # close that loop at boot.
    from .adapters import StepContext, drive
    from .adapters.base import AdapterError

    document = get(document_id)
    if document["status"] == "verified":
        raise DocumentError("that document has already been verified")

    folder_id = _upload_folder(document["run_id"])
    if not folder_id:
        # The Drive step has not finished, or it failed and dead-lettered. Say
        # so plainly: we cannot hold the bytes anywhere while we wait, and a
        # silent failure here is a client who believes they have sent it.
        raise DocumentError(
            "the folder for these documents hasn't been created yet — the team "
            "has been alerted; please try again shortly"
        )

    context = StepContext(
        run_id=document["run_id"],
        step_id=f"upload:{document_id}",
        step_key="document_upload",
        payload={},
    )

    try:
        result = await drive.upload_file(
            {
                "folder_id": folder_id,
                "name": f"{document['kind']} — {filename}",
                "content": content,
                "content_type": content_type,
            },
            context,
        )
    except AdapterError as exc:
        log.warning("document upload failed for %s: %s", document_id, exc)
        raise DocumentError(f"the upload could not be stored ({exc.error_class})") from exc

    timestamp = now_iso()
    db.execute(
        """
        UPDATE documents
           SET status = 'received', file_ref = ?, file_name = ?, file_url = ?,
               received_at = ?, review_note = NULL,
               verified_at = NULL, verified_by = NULL,
               -- The assist's verdict describes a file, not a document row.
               -- A replacement upload inherits nothing from the one it
               -- replaced (app/verification.py).
               verification_json = NULL
         WHERE id = ?
        """,
        (
            result.output["file_id"],
            filename,
            result.output.get("url"),
            timestamp,
            document_id,
        ),
    )
    log.info("document %s (%s) received for run %s", document["kind"], filename, document["run_id"])
    return get(document_id)


def _upload_folder(run_id: str) -> str | None:
    """The Drive folder this run's documents belong in, if it exists yet."""
    row = db.query_one(
        """
        SELECT output_json FROM steps
         WHERE run_id = ? AND adapter = 'drive' AND status = 'succeeded'
         ORDER BY position LIMIT 1
        """,
        (run_id,),
    )
    if not row or not row["output_json"]:
        return None

    output = json.loads(row["output_json"])
    subfolders = output.get("subfolders") or {}
    for name in _PREFERRED_SUBFOLDERS:
        if name in subfolders:
            return subfolders[name]
    return output.get("folder_id")


# ------------------------------------------------------------------- review

VERIFY = "verify"
REJECT = "reject"


def review(document_id: str, action: str, *, reviewer: str, note: str = "") -> dict:
    """Verify or reject a received document. A name is not optional."""
    document = get(document_id)

    if action not in (VERIFY, REJECT):
        raise DocumentError(f"unknown action '{action}'")
    if not reviewer.strip():
        # The column exists so that "who accepted this I-9" has an answer, and a
        # blank string is not one.
        raise DocumentError("who is signing this off? A reviewer name is required")
    if document["status"] in OUTSTANDING:
        raise DocumentError("nothing has been uploaded for that document yet")

    timestamp = now_iso()
    if action == VERIFY:
        db.execute(
            """
            UPDATE documents
               SET status = 'verified', verified_at = ?, verified_by = ?, review_note = NULL
             WHERE id = ?
            """,
            (timestamp, reviewer.strip()[:120], document_id),
        )
    else:
        # Back to outstanding, keeping the file reference: the reviewer's note
        # usually refers to what is wrong with the thing they are looking at.
        db.execute(
            """
            UPDATE documents
               SET status = 'rejected', verified_at = ?, verified_by = ?, review_note = ?
             WHERE id = ?
            """,
            (timestamp, reviewer.strip()[:120], (note.strip() or "no reason given")[:500], document_id),
        )

    log.info("document %s %sed by %s", document["kind"], action, reviewer.strip())
    return get(document_id)


# ---------------------------------------------------------------- reminders


def record_reminder(document_ids: list[str]) -> None:
    """Count a chase against each document it named."""
    if not document_ids:
        return
    placeholders = ", ".join("?" for _ in document_ids)
    db.execute(
        f"""
        UPDATE documents
           SET reminders_sent = reminders_sent + 1, reminded_at = ?
         WHERE id IN ({placeholders})
        """,
        (now_iso(), *document_ids),
    )


def summary() -> dict:
    """Counts for the operator's tiles."""
    rows = db.query("SELECT status, COUNT(*) AS n FROM documents GROUP BY status")
    counts = {row["status"]: row["n"] for row in rows}
    return {
        "outstanding": sum(counts.get(status, 0) for status in OUTSTANDING),
        "received": counts.get("received", 0),
        "verified": counts.get("verified", 0),
        "rejected": counts.get("rejected", 0),
    }
