"""Run creation and step materialisation.

Intake writes the *whole plan* before anything executes: every step of the run
exists as a row, including the ones deliberately not running. "Why didn't the
ads task get created?" should be answerable from the dashboard with "the client
didn't buy ads" — which requires `skipped` to be a row, not an absent one
(docs/03-data-model.md).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from . import db, workflows
from .config import get_settings
from .ids import canonical_json, event_key, now_iso, ulid
from .templating import build_context, evaluate_condition
from .workflows import Workflow


class IntakeError(Exception):
    """The submission cannot start a run. Always a 4xx, never a retry."""


def create_run(
    workflow_name: str,
    payload: dict,
    *,
    source: str,
    source_event_id: str | None,
) -> tuple[str, bool]:
    """Create a run and materialise its steps.

    Returns `(run_id, is_duplicate)`. A duplicate is a completely normal
    outcome — Typeform and Google Forms both retry on timeout, so the same
    submission legitimately arrives more than once.
    """
    workflow = workflows.get(workflow_name)

    missing = [key for key in workflow.required_inputs if key not in payload]
    if missing:
        raise IntakeError(f"missing required input(s): {', '.join(missing)}")

    key = event_key(workflow.name, source, source_event_id, payload)

    existing = db.query_one("SELECT id FROM runs WHERE event_key = ?", (key,))
    if existing:
        return existing["id"], True

    run_id = ulid()
    subject = str(payload.get("client_name") or payload.get("employee_name") or "")
    steps = _plan(workflow, run_id, payload)
    timestamp = now_iso()

    try:
        with db.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT INTO runs
                    (id, workflow, workflow_version, event_key, status,
                     payload_json, subject_ref, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                ON CONFLICT (event_key) DO NOTHING
                """,
                (
                    run_id,
                    workflow.name,
                    workflow.version,
                    key,
                    canonical_json(payload),
                    subject,
                    timestamp,
                    timestamp,
                ),
            )
            # Zero rows means a concurrent delivery won the race. The database
            # settles it, so there is no window where two runs exist.
            if cursor.rowcount == 0:
                raise _Duplicate()

            conn.executemany(
                """
                INSERT INTO steps
                    (id, run_id, step_key, position, adapter, action,
                     depends_on_json, when_expr, status, max_attempts,
                     next_attempt_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                steps,
            )
    except _Duplicate:
        row = db.query_one("SELECT id FROM runs WHERE event_key = ?", (key,))
        return row["id"], True

    return run_id, False


def request_report(client_id: str, client_name: str, period: str) -> tuple[str, bool]:
    """Ask for a monthly report. Same intake path as a webhook, no HMAC.

    The event key is `(client, period)` on purpose, so pressing *Generate*
    twice — or a scheduler firing twice on the 1st — produces one run rather
    than two competing drafts of the same recap. Deliberately regenerating is a
    **replay** of that run, which is also what makes it re-read the metrics: the
    usual reason to regenerate is that a number was wrong and has been fixed.
    """
    # A caller who knows the display name passes it; a scheduler firing on a
    # client ID does not, and the name that arrived with the metrics beats one
    # reconstructed from the slug. "Tonys Pizza" at the top of a recap is the
    # kind of small wrongness a client notices immediately.
    if not client_name:
        row = db.query_one(
            "SELECT client_name FROM client_metrics "
            "WHERE client_id = ? AND client_name IS NOT NULL LIMIT 1",
            (client_id,),
        )
        client_name = (row["client_name"] if row else "") or client_id

    return create_run(
        "monthly_report",
        {"client_id": client_id, "client_name": client_name, "period": period},
        source="report_request",
        source_event_id=f"{client_id}:{period}",
    )


class _Duplicate(Exception):
    """Internal: signals the ON CONFLICT path so the transaction unwinds."""


# A step that has never run, carries no error, and is not claimable until some
# point in the future: a reminder on the calendar rather than work in progress.
# The `IS NOT NULL` test comes first on purpose — SQLite would otherwise compare
# NULL to the timestamp, and the whole predicate would evaluate to NULL, which
# excludes exactly the ordinary steps this is supposed to leave alone.
SCHEDULED_PREDICATE = """
    status = 'pending'
    AND attempt = 0
    AND error_class IS NULL
    AND error_message IS NULL
    AND next_attempt_at IS NOT NULL
    AND next_attempt_at > ?
"""

_DUE_QUERY = f"""
SELECT COUNT(*) AS n
  FROM steps
 WHERE run_id = ?
   AND status IN ('running', 'pending')
   AND NOT ({SCHEDULED_PREDICATE})
"""


def _due_steps(run_id: str) -> int:
    """Open steps that are actually waiting on us rather than on the calendar."""
    return db.query_one(_DUE_QUERY, (run_id, now_iso()))["n"]


def _plan(workflow: Workflow, run_id: str, payload: dict) -> list[tuple]:
    """Turn a workflow definition into step rows for this particular payload."""
    context = build_context(payload, step_outputs={})
    rows: list[tuple] = []

    for position, step in enumerate(workflow.steps):
        try:
            should_run = evaluate_condition(step.when, context)
        except Exception as exc:
            # `when:` is evaluated here so the full plan is visible before any
            # vendor is touched. That means it may only reference run inputs and
            # config — not the outputs of other steps.
            raise IntakeError(
                f"step '{step.id}': `when:` could not be evaluated at intake "
                f"({exc}). Conditions may reference run inputs and config only."
            ) from exc

        rows.append(
            (
                ulid(),
                run_id,
                step.id,
                position,
                step.adapter,
                step.action,
                json.dumps(step.depends_on),
                step.when,
                "pending" if should_run else "skipped",
                step.max_attempts or 5,
                scheduled_at(step.after_days),
            )
        )

    return rows


def scheduled_at(after_days: float | None) -> str | None:
    """When a delayed step becomes claimable, or None for "as soon as ready".

    Measured from intake rather than from the preceding step's completion: "we
    chase the client on day 2" means two days after they signed up, not two
    days after whichever Monday call happened to finish last.

    The day is scaled by `schedule_day_seconds` so the nine-day document chase
    is demonstrable in nine seconds. The scale is the *only* thing the demo
    changes — the steps, the conditions and the ordering are the production
    ones.
    """
    if after_days is None:
        return None
    seconds = after_days * get_settings().schedule_day_seconds
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def recompute_status(run_id: str) -> str:
    """Derive run status from its steps.

    `needs_attention` rather than `failed` is deliberate: a run with one dead
    step and eight successful ones is partially provisioned, and the distinction
    changes what a human does next (docs/05-reliability.md).

    `waiting` is the same argument applied to time. Every provisioning step of
    a client onboarding can be green while three document reminders sit on the
    calendar for the next nine days, and a run that reads `running` for nine
    days teaches an operator to ignore the word — which costs them the runs that
    really are stuck.
    """
    rows = db.query("SELECT status, COUNT(*) AS n FROM steps WHERE run_id = ? GROUP BY status", (run_id,))
    counts = {row["status"]: row["n"] for row in rows}

    settled = not (counts.get("running") or counts.get("pending"))

    if counts.get("failed"):
        status = "needs_attention"
    elif not settled:
        # A step parked on a *backoff* is recovering from an error and the run
        # is not calmly waiting for anything — it is retrying. Only steps that
        # have never run and carry no error count as scheduled work.
        status = "running" if _due_steps(run_id) else "waiting"
    else:
        status = "succeeded"

    # A failed step leaves its dependents `pending` forever — correctly so, since
    # replaying the failure should let them proceed. The run is therefore not
    # complete just because it needs attention.
    completed = now_iso() if settled else None
    db.execute(
        """
        UPDATE runs
           SET status = ?, updated_at = ?, completed_at = COALESCE(?, completed_at)
         WHERE id = ?
        """,
        (status, now_iso(), completed, run_id),
    )
    return status
