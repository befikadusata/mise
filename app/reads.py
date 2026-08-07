"""Read models, shared by the JSON API and the dashboard.

Both surfaces answer the same questions — what ran, what broke, what is left —
and a dashboard that computes "succeeded" differently from `/api/runs` is a
dashboard nobody trusts the second the two disagree. So the queries live here
once and both callers render the same dictionaries.

Everything returned is plain `dict`/`list`, already JSON-decoded. Templates get
data, not `sqlite3.Row` objects with a `_json` suffix on half the keys.
"""

from __future__ import annotations

import difflib
import json

from . import budget, db, documents, runs, verification, worker
from .ids import now_iso


def _json(value: str | None):
    return json.loads(value) if value else None


def _run(row) -> dict:
    """A run row with its payload decoded and the raw column dropped."""
    out = dict(row)
    out["payload"] = _json(out.pop("payload_json", None))
    return out


# ------------------------------------------------------------------- runs


def run_list(limit: int = 50, status: str | None = None) -> list[dict]:
    """Recent runs with their step tallies.

    `steps_skipped` is counted separately and excluded from the progress
    denominator: a client who bought three services has nine steps that were
    never going to run, and "9 of 18" would read as a half-finished onboarding.
    """
    clause = "WHERE r.status = ?" if status else ""
    params = (status, limit) if status else (limit,)
    rows = db.query(
        f"""
        SELECT r.*,
               (SELECT COUNT(*) FROM steps s WHERE s.run_id = r.id) AS steps_total,
               (SELECT COUNT(*) FROM steps s WHERE s.run_id = r.id
                 AND s.status = 'succeeded') AS steps_succeeded,
               (SELECT COUNT(*) FROM steps s WHERE s.run_id = r.id
                 AND s.status = 'failed') AS steps_failed,
               (SELECT COUNT(*) FROM steps s WHERE s.run_id = r.id
                 AND s.status = 'skipped') AS steps_skipped,
               (SELECT COUNT(*) FROM steps s WHERE s.run_id = r.id
                 AND s.status IN ('pending', 'running')) AS steps_open,
               -- Open steps minus the ones sitting on a future schedule. This
               -- is what decides whether the page polls: a run whose only
               -- unfinished work is a reminder nine days out has nothing to
               -- refresh for, and a free instance should not spend its budget
               -- re-rendering it every three seconds.
               (SELECT COUNT(*) FROM steps s WHERE s.run_id = r.id
                 AND s.status IN ('pending', 'running')
                 AND NOT ({runs.SCHEDULED_PREDICATE})) AS steps_due
          FROM runs r {clause}
         ORDER BY r.created_at DESC
         LIMIT ?
        """,
        (now_iso(), *params),
    )
    return [_run(row) for row in rows]


def run_detail(run_id: str) -> dict | None:
    """One run, its whole step plan, and every vendor call underneath it.

    `None` when the run does not exist — the caller decides whether that is a
    404 page or a 404 JSON body.
    """
    run = db.query_one("SELECT * FROM runs WHERE id = ?", (run_id,))
    if not run:
        return None

    steps = db.query("SELECT * FROM steps WHERE run_id = ? ORDER BY position", (run_id,))
    attempts = db.query(
        """
        SELECT a.* FROM step_attempts a
          JOIN steps s ON s.id = a.step_id
         WHERE s.run_id = ?
         ORDER BY a.created_at, a.attempt_no
        """,
        (run_id,),
    )

    by_step: dict[str, list] = {}
    for attempt in attempts:
        row = dict(attempt)
        row["request"] = _json(row.pop("request_json", None))
        row["response"] = _json(row.pop("response_json", None))
        by_step.setdefault(row["step_id"], []).append(row)

    return {
        "run": _run(run),
        "steps": [_step(step, by_step) for step in steps],
        "documents": [_document(doc) for doc in db.query(
            "SELECT * FROM documents WHERE run_id = ? ORDER BY required DESC, label", (run_id,)
        )],
    }


def _document(row) -> dict:
    document = dict(row)
    # Decoded here so the template renders a hint rather than parsing one. The
    # column stays raw JSON on the row for anything reading the table directly.
    document["assist"] = verification.describe(document.get("verification_json"))
    return document


def _step(row, attempts_by_step: dict[str, list]) -> dict:
    step = dict(row)
    step["depends_on"] = _json(step.pop("depends_on_json", None)) or []
    step["inputs"] = _json(step.pop("inputs_json", None))
    step["output"] = _json(step.pop("output_json", None))
    step["attempts"] = attempts_by_step.get(step["id"], [])
    return step


# ---------------------------------------------------------------- reports


def _report(row) -> dict:
    out = dict(row)
    out["metrics"] = _json(out.pop("input_metrics_json", None)) or []
    out["validation"] = _json(out.pop("validation_json", None)) or {}
    out["flags"] = out["validation"].get("flags", [])
    out["text"] = out["edited_text"] or out["output_text"]
    out["edit_ratio"] = _edit_ratio(out["output_text"], out["edited_text"])
    return out


def _edit_ratio(draft: str | None, edited: str | None) -> float | None:
    """How much of the draft the reviewer rewrote, 0.0–1.0.

    A free and honest quality metric: if reviewers are rewriting 60% of every
    recap, the prompt needs work — or the model does — and this says so rather
    than letting everyone assume it is fine (docs/06-ai-features.md).
    """
    if not draft or edited is None:
        return None
    return round(1 - difflib.SequenceMatcher(None, draft, edited).ratio(), 3)


def report_list(limit: int = 50) -> list[dict]:
    return [
        _report(row)
        for row in db.query(
            "SELECT * FROM reports ORDER BY created_at DESC LIMIT ?", (limit,)
        )
    ]


def report_detail(report_id: str) -> dict | None:
    row = db.query_one("SELECT * FROM reports WHERE id = ?", (report_id,))
    return _report(row) if row else None


def reportable_clients() -> list[dict]:
    """Clients with metrics on file, and the state of each period's report.

    Driven off `client_metrics` rather than a client list, because Mise does not
    own one — it owns the numbers it was given (docs/01-problem-and-scope.md).
    `validated` versus `metrics` is the interesting column: it is what decides
    whether the generator will run at all.
    """
    return [
        dict(row)
        for row in db.query(
            """
            SELECT m.client_id,
                   MAX(m.client_name)                      AS client_name,
                   m.period,
                   COUNT(*)                                AS metrics,
                   SUM(m.validated_by IS NOT NULL)         AS validated,
                   MAX(r.id)                               AS report_id,
                   MAX(r.status)                           AS report_status
              FROM client_metrics m
              LEFT JOIN reports r
                     ON r.client_id = m.client_id AND r.period = m.period
             GROUP BY m.client_id, m.period
             ORDER BY m.period DESC, client_name
            """
        )
    ]


# ------------------------------------------------------------- operations


def dead_letters(include_resolved: bool = False, limit: int = 200) -> list[dict]:
    clause = "" if include_resolved else "WHERE d.resolved_at IS NULL"
    rows = db.query(
        f"""
        SELECT d.*, s.step_key, s.adapter, s.action, r.subject_ref, r.workflow
          FROM dead_letters d
          JOIN steps s ON s.id = d.step_id
          JOIN runs  r ON r.id = d.run_id
          {clause}
         ORDER BY d.created_at DESC
         LIMIT ?
        """,
        (limit,),
    )
    out = []
    for row in rows:
        item = dict(row)
        item["payload"] = _json(item.pop("payload_json", None))
        out.append(item)
    return out


def metrics() -> dict:
    """Operational counters. The dashboard renders these as tiles."""
    runs_by_status = {
        row["status"]: row["n"]
        for row in db.query("SELECT status, COUNT(*) AS n FROM runs GROUP BY status")
    }
    steps_failed = [
        dict(row)
        for row in db.query(
            """
            SELECT adapter, error_class, COUNT(*) AS n
              FROM steps WHERE status = 'failed'
             GROUP BY adapter, error_class
            """
        )
    ]
    latency = db.query_one(
        "SELECT AVG(latency_ms) AS mean, MAX(latency_ms) AS max FROM step_attempts"
    )
    open_dlq = db.query_one(
        "SELECT COUNT(*) AS n FROM dead_letters WHERE resolved_at IS NULL"
    )
    # Steps parked on a backoff schedule. Distinct from "pending" in the plain
    # sense: these are recovering, and a number that climbs is the early signal
    # of a vendor problem that has not yet dead-lettered anything.
    retrying = db.query_one(
        "SELECT COUNT(*) AS n FROM steps "
        "WHERE status = 'pending' AND next_attempt_at IS NOT NULL"
    )
    ledger_size = db.query_one("SELECT COUNT(*) AS n FROM remote_refs")
    reports_by_status = {
        row["status"]: row["n"]
        for row in db.query("SELECT status, COUNT(*) AS n FROM reports GROUP BY status")
    }

    return {
        "runs_total": runs_by_status,
        "reports_total": reports_by_status,
        "documents": documents.summary(),
        "steps_failed_total": steps_failed,
        "steps_retrying": retrying["n"],
        "dead_letters_open": open_dlq["n"],
        "remote_refs_total": ledger_size["n"],
        "adapter_latency_ms": {"mean": latency["mean"], "max": latency["max"]},
        "rate_budget": {
            name: budget.snapshot(name) for name in ("monday", "slack", "drive", "llm")
        },
        "worker_last_tick_at": worker.last_tick_at(),
    }
