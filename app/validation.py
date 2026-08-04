"""Deterministic post-generation validation.

The guardrail on the report generator is **not** a second model grading the
first. It is arithmetic: every number in the draft must be a number somebody
supplied. That matters more than it sounds, because the strength of a plain
containment check is *independent of model quality* — it works exactly as well
against a 4B model running on a laptop as against a frontier one, which is what
makes "$0 of LLM spend" a defensible engineering decision rather than a
compromise (docs/06-ai-features.md).

Three checks, no network, no model, no state:

1. **Numeric containment** — every number traces back to an input metric.
2. **Shape** — a recap within its word bounds, and exactly three recommendations.
3. **Banned phrases** — the vocabulary of claims we cannot source.

A failing check never discards the draft. It flags it, and the reviewer sees the
flag next to the sentence that caused it. A silent regeneration loop would hide
precisely the failure mode this exists to surface.
"""

from __future__ import annotations

import re

# Matches 9400, 9,400, 38.2, 4.6 — the forms a model actually writes. The
# surrounding %, $, or 'x' is deliberately not captured: containment is a
# question about the quantity, not about how it was decorated.
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")

# A heading, a bold line, or a bare line naming the section. Models vary in how
# they mark it up and rejecting a good draft over a missing '##' would be
# pedantry with a cost.
_RECOMMENDATIONS_HEADING = re.compile(
    r"^\s*(?:#{1,6}\s*|\*\*)?recommendations\b.*$", re.IGNORECASE | re.MULTILINE
)
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(?P<text>\S.*)$", re.MULTILINE)
_HEADING_LINE = re.compile(r"^\s*(?:#{1,6}\s*|\*\*)?(recap|summary)\b.*$", re.IGNORECASE)

TOLERANCE = 1e-6


def numbers_in(text: str) -> list[tuple[str, float]]:
    """Every number in the text, as (as-written, numeric value).

    The as-written form is kept so a flag can quote what the model actually
    said — "9,400" and "9400" are the same quantity and a reviewer looking for
    the offending sentence needs the string that is on the page.
    """
    found = []
    for match in _NUMBER.finditer(text or ""):
        raw = match.group(0).rstrip(",")
        try:
            found.append((raw, float(raw.replace(",", ""))))
        except ValueError:  # pragma: no cover - the regex cannot produce this
            continue
    return found


def split_sections(text: str) -> tuple[str, list[str]]:
    """(recap, recommendations). Both may be empty — that is a finding, not an
    error to raise."""
    text = (text or "").strip()
    heading = _RECOMMENDATIONS_HEADING.search(text)
    if not heading:
        return _strip_heading(text), []

    recap = _strip_heading(text[: heading.start()])
    tail = text[heading.end() :]
    return recap, [m.group("text").strip() for m in _BULLET.finditer(tail)]


def _strip_heading(block: str) -> str:
    lines = [line for line in block.strip().splitlines() if not _HEADING_LINE.match(line)]
    return "\n".join(lines).strip()


def check(
    text: str,
    metrics: list[dict],
    *,
    min_words: int = 100,
    max_words: int = 200,
    recommendations: int = 3,
    banned_phrases: list[str] | None = None,
    allowed_numbers: list[float] | None = None,
) -> dict:
    """Validate a draft. Returns flags; never raises, never rewrites.

    `allowed_numbers` carries the values that are legitimately in the text
    without being metrics — the year and month of the period being reported on.
    Without it, "July 2026" would be flagged as a fabricated 2026.
    """
    supported = [float(m["value"]) for m in metrics] + list(allowed_numbers or [])
    recap, recs = split_sections(text)
    flags: list[dict] = []

    # --- 1. numeric containment ------------------------------------------
    unsupported = []
    for written, value in numbers_in(text):
        if not any(abs(value - candidate) < TOLERANCE for candidate in supported):
            unsupported.append(written)
    for written in dict.fromkeys(unsupported):  # de-duplicated, order preserved
        flags.append(
            {
                "code": "unsupported_number",
                "message": f"“{written}” does not appear in the supplied metrics",
                "evidence": _sentence_containing(text, written),
            }
        )

    # --- 2. shape ---------------------------------------------------------
    words = len(recap.split())
    if not recap:
        flags.append({"code": "missing_recap", "message": "no recap section was produced"})
    elif not min_words <= words <= max_words:
        flags.append(
            {
                "code": "recap_length",
                "message": f"recap is {words} words, expected {min_words}–{max_words}",
            }
        )

    if len(recs) != recommendations:
        flags.append(
            {
                "code": "recommendation_count",
                "message": f"{len(recs)} recommendation(s), expected exactly {recommendations}",
            }
        )

    # --- 3. banned phrases -------------------------------------------------
    lowered = (text or "").lower()
    for phrase in banned_phrases or []:
        if phrase.lower() in lowered:
            flags.append(
                {
                    "code": "banned_phrase",
                    "message": f"“{phrase}” claims something we cannot source",
                    "evidence": _sentence_containing(text, phrase),
                }
            )

    return {
        "ok": not flags,
        "flags": flags,
        "stats": {
            "recap_words": words,
            "recommendations": len(recs),
            "numbers_used": len(numbers_in(text)),
            "metrics_supplied": len(metrics),
        },
    }


def _sentence_containing(text: str, needle: str) -> str:
    """The sentence a flag refers to, so the reviewer does not have to hunt."""
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text or ""):
        if needle.lower() in sentence.lower():
            return sentence.strip()
    return ""
