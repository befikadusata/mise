"""The two non-AI halves of the report generator: the gate and the check.

The model sits between these, and both of them are deterministic. That ordering
is the whole safety argument:

* `load_metrics` decides whether the model is allowed to run at all. If a
  required number is missing, or present but not signed off by a human, the run
  **stops** — it does not generate a report with a hole in it, and it certainly
  does not let the model fill the hole. The refusal is a dead letter with the
  missing list attached, so it alerts and is replayable the moment the number
  arrives.
* `store_draft` decides what the reviewer sees. It runs the containment,
  shape, and phrase checks from `app/validation.py` and stores the flags next to
  the draft.

A flagged draft is still a *successful* step. The pipeline did its job: it
caught the problem and put it in front of a person. Failing the step would send
a "report generation failed" alert for a report that generated fine and needs
thirty seconds of editing (docs/06-ai-features.md).
"""

from __future__ import annotations

import json
import logging

from .. import db, notify, prompts, validation
from ..ids import now_iso, ulid
from .base import AdapterError, ErrorClass, Result

log = logging.getLogger("mise.reports")


# ------------------------------------------------------------------ the gate


async def load_metrics(inputs: dict, ctx) -> Result:
    """Assert every required metric is present and human-validated."""
    client_id = inputs["client_id"]
    period = inputs["period"]
    required = list(inputs.get("required") or [])
    optional = list(inputs.get("optional") or [])

    rows = {
        row["metric_key"]: dict(row)
        for row in db.query(
            "SELECT * FROM client_metrics WHERE client_id = ? AND period = ?",
            (client_id, period),
        )
    }

    missing = [spec["key"] for spec in required if spec["key"] not in rows]
    # Present but nobody has checked it. Treated exactly as harshly as absent:
    # an unvalidated number in a client-facing recap is the failure this whole
    # feature is designed around, and "it was in the sheet" is not validation.
    unvalidated = [
        spec["key"]
        for spec in required
        if spec["key"] in rows and not rows[spec["key"]]["validated_by"]
    ]

    report_id = _upsert_report(
        client_id=client_id,
        client_name=inputs.get("client_name") or client_id,
        period=period,
        run_id=ctx.run_id,
    )

    if missing or unvalidated:
        problem = _describe(missing, unvalidated)
        _mark_blocked(report_id, missing, unvalidated)
        # Terminal, not retryable: a metric nobody has entered will not appear
        # because we asked again in four seconds. It becomes a dead letter with
        # the exact list attached, an alert to the account manager, and a
        # one-click replay for when the number lands.
        raise AdapterError(ErrorClass.TERMINAL, f"cannot generate report — {problem}")

    metrics = [
        _metric(spec, rows[spec["key"]])
        for spec in required + optional
        if spec["key"] in rows and rows[spec["key"]]["validated_by"]
    ]

    return Result(
        output={
            "report_id": report_id,
            "client_id": client_id,
            "client_name": inputs.get("client_name") or client_id,
            "period": period,
            "metrics": metrics,
        }
    )


def _metric(spec: dict, row: dict) -> dict:
    """One metric as the model and the reviewer both see it.

    `display` is computed once, here, so the string in the prompt is the string
    on the review screen. The reviewer is checking the draft against the inputs;
    two formatters would eventually show them a different number than the model
    was given, which defeats the exercise.
    """
    unit = row["unit"] or spec.get("unit")
    return {
        "key": spec["key"],
        "label": spec.get("label", spec["key"]),
        "value": row["value"],
        "unit": unit,
        "display": prompts.display_value(row["value"], unit),
        "source": row["source"],
        "validated_by": row["validated_by"],
    }


def _describe(missing: list[str], unvalidated: list[str]) -> str:
    parts = []
    if missing:
        parts.append(f"missing metric(s): {', '.join(sorted(missing))}")
    if unvalidated:
        parts.append(f"not yet validated by a human: {', '.join(sorted(unvalidated))}")
    return "; ".join(parts)


# ----------------------------------------------------------------- the check


async def store_draft(inputs: dict, ctx) -> Result:
    """Validate the draft deterministically and file it for review."""
    rules = dict(inputs.get("rules") or {})
    metrics = list(inputs.get("metrics") or [])
    period = inputs["period"]

    result = validation.check(
        inputs["text"],
        metrics,
        min_words=int(rules.get("recap_min_words", 100)),
        max_words=int(rules.get("recap_max_words", 200)),
        recommendations=int(rules.get("recommendations", 3)),
        banned_phrases=list(rules.get("banned_phrases") or []),
        # The period is not a metric, but "July 2026" is not a fabricated 2026.
        allowed_numbers=_period_numbers(period),
    )

    status = "needs_review" if result["ok"] else "flagged"
    db.execute(
        """
        UPDATE reports
           SET status = ?, prompt_version = ?, driver = ?, model = ?,
               fallback_reason = ?,
               input_metrics_json = ?, output_text = ?, validation_json = ?,
               run_id = ?, updated_at = ?
         WHERE id = ?
        """,
        (
            status,
            inputs.get("prompt_version"),
            inputs.get("driver"),
            inputs.get("model"),
            # Cleared on a regeneration that succeeds, so a report never keeps
            # claiming it was drafted offline after the provider came back.
            inputs.get("fallback_reason") or None,
            json.dumps(metrics),
            inputs["text"],
            json.dumps(result),
            ctx.run_id,
            now_iso(),
            inputs["report_id"],
        ),
    )

    codes = sorted({flag["code"] for flag in result["flags"]})
    log.info("report %s -> %s %s", inputs["report_id"], status, codes or "")

    await notify.review_ready(
        report_id=inputs["report_id"],
        client_name=inputs.get("client_name") or "",
        period=period,
        status=status,
        flags=codes,
    )

    return Result(
        output={
            "report_id": inputs["report_id"],
            "status": status,
            "flags": result["flags"],
            "stats": result["stats"],
        }
    )


def _period_numbers(period: str) -> list[float]:
    try:
        year, month = period.split("-")
        return [float(year), float(month)]
    except (ValueError, AttributeError):
        return []


# --------------------------------------------------------------- persistence


def _upsert_report(*, client_id: str, client_name: str, period: str, run_id: str) -> str:
    """One report row per (client, period), created before the model runs.

    Created up front so a *blocked* report is a visible thing with a status,
    not merely an absence. "Where is Tony's July recap?" should be answerable
    from the reports page.
    """
    existing = db.query_one(
        "SELECT id, status FROM reports WHERE client_id = ? AND period = ?",
        (client_id, period),
    )

    if existing and existing["status"] == "approved":
        # Replaying a run must not silently overwrite copy a human signed off
        # on. Rejecting the approved version first is a deliberate act, which
        # is the correct amount of friction for undoing an approval.
        raise AdapterError(
            ErrorClass.TERMINAL,
            f"the {period} report for {client_id} is already approved — "
            "reject it before regenerating",
        )

    if existing:
        db.execute(
            "UPDATE reports SET client_name = ?, run_id = ?, status = 'draft', "
            "updated_at = ? WHERE id = ?",
            (client_name, run_id, now_iso(), existing["id"]),
        )
        return existing["id"]

    report_id = ulid()
    db.execute(
        """
        INSERT INTO reports (id, client_id, client_name, period, status, run_id,
                             created_at, updated_at)
        VALUES (?, ?, ?, ?, 'draft', ?, ?, ?)
        """,
        (report_id, client_id, client_name, period, run_id, now_iso(), now_iso()),
    )
    return report_id


def _mark_blocked(report_id: str, missing: list[str], unvalidated: list[str]) -> None:
    db.execute(
        "UPDATE reports SET status = 'blocked', validation_json = ?, updated_at = ? "
        "WHERE id = ?",
        (
            json.dumps(
                {
                    "ok": False,
                    "flags": [
                        {"code": "missing_metric", "message": f"no value for {key}"}
                        for key in sorted(missing)
                    ]
                    + [
                        {
                            "code": "unvalidated_metric",
                            "message": f"{key} has not been validated by a human",
                        }
                        for key in sorted(unvalidated)
                    ],
                    "stats": {},
                }
            ),
            now_iso(),
            report_id,
        ),
    )


ACTIONS = {"load_metrics": load_metrics, "store_draft": store_draft}
