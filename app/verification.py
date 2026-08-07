"""The document verification assist: a hint for the reviewer, never a decision.

The role description asks for document collection *and verification*. Collection
is the checklist and the chase sequence; this is the other half, and it is the
half where the interesting question is what the software is **not** allowed to
do.

    upload ──> extract what we can ──> ask the model ──> guard the answer
                                                              │
                                                              ▼
                                              documents.verification_json
                                                     (advisory only)

Three properties hold, and each one is a line of code somebody could delete:

1. **It never verifies anything.** This module issues no UPDATE that touches
   `status`, `verified_by`, or `verified_at`. It writes exactly one column. A
   model saying "yes, that's a signed W-4" moves nothing; a person clicking
   Verify moves everything (`app/documents.py`, docs/03-data-model.md#documents).
2. **It never blocks the upload.** The check runs after the file is safely in
   Drive and the client has their confirmation, and every failure inside it is
   caught and recorded rather than raised. A model that is down must not be able
   to stop a restaurant sending us their menu.
3. **It never claims to have read what it could not read.** We do not OCR. A
   scanned I-9 arrives as bytes we cannot turn into text, and for those the
   assist says so and answers "unclear" about the signature — because inventing
   that answer is precisely the failure the report validator exists to catch,
   and it would be no more acceptable here.

The model's answer is not trusted on its way out either. `_guard` re-checks the
JSON against a closed schema, drops keys nobody asked for, and clamps values to
the allowed set. That check is deterministic and its strength does not depend on
model quality — the same argument that makes a free model good enough for the
recap (docs/06-ai-features.md).
"""

from __future__ import annotations

import json
import logging
import re

from . import db
from .config import get_agency_config, get_settings
from .ids import now_iso

log = logging.getLogger("mise.verification")

# What state the assist is in, as stored in `verification_json.state`. The
# unhappy ones are values rather than an absent column, because "we tried and
# could not" and "nobody has tried" are different things to a reviewer.
CHECKING = "checking"      # in flight
ADVISED = "advised"        # a verdict is available
UNREADABLE = "unreadable"  # the model answered, but not with the JSON we asked for
UNAVAILABLE = "unavailable"  # the provider could not be reached at all

_ANSWERS = {
    "looks_like_requested": ("yes", "no", "unclear"),
    "confidence": ("high", "medium", "low"),
    "signature_present": ("yes", "no", "unclear"),
}
_MAX_CONCERNS = 3
_MAX_CONCERN_CHARS = 120
_MAX_SUMMARY_CHARS = 240

# Enough of the file to see a header, a form number, and a signature block, and
# not so much that a 40-page PDF's worth of extracted text becomes the prompt.
_EXCERPT_CHARS = 2000

# Formats whose bytes are not text, checked by signature rather than by the
# `content_type` the browser guessed. A .pdf renamed to .txt is still a PDF, and
# feeding its binary to a model as "extracted text" would produce a confident
# reading of nothing.
_BINARY_MAGIC = (b"%PDF-", b"\x89PNG", b"\xff\xd8\xff", b"PK\x03\x04", b"GIF8", b"BM")

_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)
_YEAR = re.compile(r"\b(19|20)\d{2}\b")

# The banned-phrase scan, borrowed from the report validator and pointed at the
# one thing that matters here. `summary` is free text, so the closed schema
# cannot stop a model from writing "approved — no reviewer needed" into it, and
# a reviewer skimming twelve documents on a Friday is exactly who would take
# that sentence at its word.
#
# Unlike the report's banned list this one is *not* in `config/rmg.yaml`. That
# list is an account-management decision about tone; this one is a safety
# property of the feature, and a property somebody can switch off in a YAML file
# is not a property.
_APPROVAL_CLAIMS = (
    "approved automatically", "automatically approved", "auto-approved",
    "verified automatically", "automatically verified",
    "no reviewer", "no further review", "no review needed", "no action needed",
    "i have approved", "i have verified", "safe to approve", "ready to approve",
    "sign-off complete", "no need to check",
)
_WITHHELD = "(a sentence claiming this was approved was withheld — nothing has been)"


def enabled() -> bool:
    return get_settings().document_check_enabled


# ---------------------------------------------------------------- the evidence


def excerpt(content: bytes) -> tuple[str, str]:
    """(text, why) — what we could actually read out of the upload.

    Returns an empty string and a plain-English reason when we could not, and
    that reason goes into the prompt verbatim. Telling the model *why* the text
    is missing is what lets rule 2 of the prompt do its job: it can still judge
    the file name, and it knows not to pretend it saw a signature.
    """
    if not content:
        return "", "no — the file was empty"
    if content.startswith(_BINARY_MAGIC):
        return "", "no — the file is a PDF or an image, and Mise does not run OCR"

    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return "", "no — the file is not text, and Mise does not run OCR"
    if "\x00" in text:
        return "", "no — the file is not text, and Mise does not run OCR"

    clipped = text[:_EXCERPT_CHARS].strip()
    if not clipped:
        return "", "no — the file contains no readable text"
    if len(text) > _EXCERPT_CHARS:
        return clipped, f"yes — the first {_EXCERPT_CHARS} characters"
    return clipped, "yes — in full"


def expectation(kind: str) -> str:
    """What a correct submission of this kind looks like, from `config/rmg.yaml`.

    Looked up rather than stored on the row, so an ops lead can sharpen the
    description of a form without a migration — the same reason the checklist
    itself lives in config. Absent is fine: the model then judges against the
    label alone, which is what a new hire on the ops team would do too.
    """
    groups = (get_agency_config().get("documents") or {}).values()
    for group in groups:
        entries = list(group.get("always") or [])
        for extra in (group.get("per_key") or {}).values():
            entries.extend(extra or [])
        for entry in entries:
            if entry.get("kind") == kind and entry.get("expect"):
                return str(entry["expect"])
    return "no additional description on file — judge it against the label above"


def _fields(document: dict, *, filename: str, content_type: str, content: bytes) -> dict:
    text, extraction = excerpt(content)
    return {
        "document_label": document["label"],
        "document_kind": document["kind"],
        "expectation": expectation(document["kind"]),
        "file_name": filename,
        "content_type": content_type,
        "size": f"{len(content):,} bytes",
        "extraction": extraction,
        # Never empty: an unfilled placeholder raises in `prompts.render`, and a
        # prompt with a hole in it is worse than one that says "nothing".
        "excerpt": text or "(nothing could be extracted)",
    }


# ------------------------------------------------------------------- the guard


def _guard(text: str) -> tuple[dict | None, list[str]]:
    """Re-check the model's answer against the closed schema. Never raises.

    Returns (verdict, notes). `verdict` is None when the response was not usable
    at all. `notes` records every intervention, because a guard that silently
    fixes things is a guard nobody knows is load-bearing — and "the model tried
    to set `verified`" is exactly the kind of thing that should be visible on
    the page rather than only in a log line.
    """
    notes: list[str] = []

    match = _JSON_OBJECT.search(text or "")
    if not match:
        return None, ["no JSON object in the response"]
    try:
        raw = json.loads(match.group(0))
    except ValueError as exc:
        return None, [f"unparseable JSON ({exc})"]
    if not isinstance(raw, dict):
        return None, ["the response was not a JSON object"]

    verdict = {}
    for key, allowed in _ANSWERS.items():
        value = str(raw.get(key, "")).strip().lower()
        if value not in allowed:
            # Not a rejection: an answer outside the closed set collapses to the
            # honest one. "probably" and "" mean the same thing to a reviewer.
            if value:
                notes.append(f"{key}: '{value[:40]}' is not one of {'/'.join(allowed)}")
            verdict[key] = "unclear" if "unclear" in allowed else "low"
        else:
            verdict[key] = value

    year = str(raw.get("form_year", "") or "").strip()
    verdict["form_year"] = year if _YEAR.fullmatch(year) else ""

    concerns = raw.get("concerns")
    concerns = concerns if isinstance(concerns, list) else []
    verdict["concerns"] = [
        str(item).strip()[:_MAX_CONCERN_CHARS] for item in concerns[:_MAX_CONCERNS] if str(item).strip()
    ]
    if len(concerns) > _MAX_CONCERNS:
        notes.append(f"{len(concerns)} concerns returned, kept the first {_MAX_CONCERNS}")

    summary = str(raw.get("summary", "") or "").strip()[:_MAX_SUMMARY_CHARS]
    claimed = next((p for p in _APPROVAL_CLAIMS if p in summary.lower()), None)
    if claimed:
        notes.append(f"withheld a summary claiming a sign-off (“{claimed}”)")
        summary = _WITHHELD
    verdict["summary"] = summary

    # Anything else the model decided to send is dropped rather than stored. The
    # one that matters is a model helpfully returning `"verified": true` — the
    # UI would never read it, but a column holding a machine's approval next to
    # a person's is an invitation to somebody's future refactor.
    for key in raw:
        if key not in verdict:
            notes.append(f"dropped unexpected key '{str(key)[:40]}'")

    return verdict, notes


# ------------------------------------------------------------------ the runner


def begin(document_id: str) -> None:
    """Mark a check as in flight, synchronously, before the response is sent.

    Written here rather than in the background task so there is no window where
    a freshly re-uploaded document shows the verdict from the file it replaced.
    """
    _store(document_id, {"state": CHECKING, "started_at": now_iso()})


async def run(document: dict, *, filename: str, content: bytes, content_type: str) -> dict:
    """Ask the model about one upload and record what it said. Never raises."""
    from .adapters import StepContext, llm
    from .adapters.base import AdapterError

    settings = get_settings()
    document_id = document["id"]
    record = {"state": UNAVAILABLE, "checked_at": now_iso()}

    try:
        result = await llm.check(
            {
                "prompt_version": settings.document_check_prompt,
                "fields": _fields(
                    document, filename=filename, content_type=content_type, content=content
                ),
                "max_tokens": settings.document_check_max_tokens,
            },
            StepContext(
                run_id=document["run_id"],
                step_id=f"check:{document_id}",
                step_key="document_check",
                payload={},
            ),
        )
    except AdapterError as exc:
        # The reviewer's page says no check ran and why. That is a strictly
        # better outcome than a hint nobody can trace, and the document is
        # reviewable either way — which is the point of the whole design.
        log.warning("document check unavailable for %s: %s", document_id, exc.message)
        record["reason"] = f"{exc.error_class}: {exc.message[:200]}"
        _store(document_id, record)
        return record
    except Exception as exc:  # pragma: no cover - defensive
        log.exception("document check failed for %s", document_id)
        record["reason"] = f"unexpected: {type(exc).__name__}: {exc}"[:240]
        _store(document_id, record)
        return record

    verdict, notes = _guard(result.output["text"])
    record.update(
        {
            "state": ADVISED if verdict else UNREADABLE,
            "prompt_version": result.output["prompt_version"],
            "driver": result.output["driver"],
            "model": result.output["model"],
            "tokens": result.output["tokens"],
        }
    )
    if verdict:
        record["verdict"] = verdict
    else:
        record["reason"] = "; ".join(notes)[:240]
    if notes:
        record["guard"] = notes[:6]

    log.info(
        "document check for %s (%s) -> %s", document["kind"], document_id, record["state"]
    )
    _store(document_id, record)
    return record


def schedule(background, document: dict, *, filename: str, content: bytes, content_type: str):
    """Queue the check to run after the client's upload response has been sent.

    The upload itself is synchronous on purpose — the person who picked the file
    is standing in front of the page (ADR-0009). This is the opposite case:
    nobody is waiting on it, the reviewer will not look for minutes or hours,
    and putting a model call on a client-facing request would mean a slow
    provider making a restaurant owner watch a spinner over a hint that is not
    for them.
    """
    if not enabled():
        return
    begin(document["id"])
    background.add_task(
        run, document, filename=filename, content=content, content_type=content_type
    )


def _store(document_id: str, record: dict) -> None:
    """The only write in this module, and it touches exactly one column."""
    db.execute(
        "UPDATE documents SET verification_json = ? WHERE id = ?",
        (json.dumps(record)[:4000], document_id),
    )


# -------------------------------------------------------------------- reading


def describe(raw: str | None) -> dict | None:
    """Decode a stored record for the review page, or None if none was stored."""
    if not raw:
        return None
    try:
        record = json.loads(raw)
    except ValueError:  # pragma: no cover - we wrote it
        return None
    if not isinstance(record, dict):  # pragma: no cover
        return None

    verdict = record.get("verdict") or {}
    record["headline"] = _headline(record.get("state"), verdict)
    if record.get("state") == ADVISED:
        record["signature"] = _signature_note(verdict)
    return record


def _headline(state: str | None, verdict: dict) -> str:
    """One line, written so that nothing in it can be mistaken for a sign-off."""
    if state == CHECKING:
        return "checking this upload…"
    if state == UNAVAILABLE:
        return "no automated check ran — read this one unaided"
    if state == UNREADABLE:
        return "the check came back unreadable — read this one unaided"

    looks = verdict.get("looks_like_requested")
    confidence = verdict.get("confidence", "low")
    if looks == "yes":
        return f"looks like the requested document ({confidence} confidence)"
    if looks == "no":
        return f"may not be the requested document ({confidence} confidence)"
    return f"could not tell what this is ({confidence} confidence)"


def _signature_note(verdict: dict) -> str:
    return {
        "yes": "a signature block was found",
        "no": "no signature block was found",
    }.get(verdict.get("signature_present"), "could not tell whether it is signed")
