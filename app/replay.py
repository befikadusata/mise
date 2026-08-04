"""Replaying runs and steps after a failure.

Replay is only safe because of the ledger. Re-running a nine-step onboarding
whose first six steps succeeded re-executes exactly the seventh: the earlier six
find their `remote_refs` entry and complete without touching a vendor. Without
that, "replay" would mean "provision the client a second time", which is why
most systems make you fix it by hand instead.

Two modes, because they answer different questions:

* `failed` — the operational one. Fix the token, click replay, the dead-lettered
  step runs again and its dependents unblock.
* `all` — the proof. Reset *every* step, including the successful ones, and run
  the whole workflow again from scratch. The vendor state must come out
  byte-identical. `make prove-idempotency` uses this.
"""

from __future__ import annotations

from . import db
from .ids import now_iso


class ReplayError(Exception):
    """The run or step cannot be replayed as asked."""


_RESET_STEP = """
UPDATE steps
   SET status = 'pending',
       attempt = 0,
       rate_limit_deferrals = 0,
       next_attempt_at = NULL,
       claimed_by = NULL,
       claimed_at = NULL,
       -- Cleared, unlike on a retry. The worker preserves `started_at` across
       -- retries on purpose, so a step's duration covers every attempt and the
       -- backoff between them. A replay is not another attempt at the same
       -- execution — it is a new one, and keeping the old start would report a
       -- 300ms step as having taken the 40 minutes since it first ran.
       started_at = NULL,
       completed_at = NULL,
       error_class = NULL,
       error_message = NULL,
       output_json = NULL
 WHERE id = ?
"""


def replay_run(run_id: str, mode: str = "failed") -> dict:
    """Put a run's steps back on the queue. Returns what was reset."""
    if mode not in ("failed", "all"):
        raise ReplayError(f"unknown replay mode '{mode}' (use 'failed' or 'all')")

    run = db.query_one("SELECT * FROM runs WHERE id = ?", (run_id,))
    if not run:
        raise ReplayError(f"no run '{run_id}'")

    # `skipped` is never reset. The `when:` condition was evaluated at intake
    # against this same payload, so its verdict still holds — replaying a run
    # must not quietly start provisioning services the client never bought.
    statuses = ("failed", "succeeded") if mode == "all" else ("failed",)
    placeholders = ",".join("?" * len(statuses))
    steps = db.query(
        f"SELECT id, step_key FROM steps WHERE run_id = ? AND status IN ({placeholders})",
        (run_id, *statuses),
    )
    if not steps:
        raise ReplayError(f"run '{run_id}' has no {' or '.join(statuses)} steps to replay")

    timestamp = now_iso()
    with db.transaction() as conn:
        for step in steps:
            conn.execute(_RESET_STEP, (step["id"],))
        conn.execute(
            """
            UPDATE dead_letters
               SET resolved_at = ?, resolved_by = 'operator', resolution = 'replayed'
             WHERE run_id = ? AND resolved_at IS NULL
            """,
            (timestamp, run_id),
        )
        conn.execute(
            """
            UPDATE runs SET status = 'running', updated_at = ?, completed_at = NULL
             WHERE id = ?
            """,
            (timestamp, run_id),
        )

    return {
        "run_id": run_id,
        "mode": mode,
        "steps_reset": [step["step_key"] for step in steps],
    }


def retry_step(step_id: str) -> dict:
    """Re-queue a single step — the narrow fix, when only one thing broke."""
    step = db.query_one("SELECT * FROM steps WHERE id = ?", (step_id,))
    if not step:
        raise ReplayError(f"no step '{step_id}'")
    if step["status"] == "running":
        raise ReplayError("step is currently running")

    timestamp = now_iso()
    with db.transaction() as conn:
        conn.execute(_RESET_STEP, (step_id,))
        conn.execute(
            """
            UPDATE dead_letters
               SET resolved_at = ?, resolved_by = 'operator', resolution = 'replayed'
             WHERE step_id = ? AND resolved_at IS NULL
            """,
            (timestamp, step_id),
        )
        conn.execute(
            "UPDATE runs SET status = 'running', updated_at = ?, completed_at = NULL WHERE id = ?",
            (timestamp, step["run_id"]),
        )

    return {"run_id": step["run_id"], "step_key": step["step_key"], "status": "pending"}
