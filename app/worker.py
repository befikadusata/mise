"""The orchestrator loop: claim → execute → record.

The loop is deliberately dull. All the state lives in SQLite, so the process is
disposable: kill it mid-run and the next tick picks the run back up from
whichever step was pending. Crash recovery is `reclaim_stale()` plus
search-before-create in the adapters — between them, a worker that dies with a
vendor call in flight cannot produce a duplicate.

Every failure goes through `retry.decide()`. Nothing in this file inspects an
exception to guess whether it is worth trying again; that judgement belongs to
the classification, and keeping it there is what stops "retry harder" from
quietly becoming the answer to a validation error.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
from datetime import datetime, timedelta, timezone

from . import adapters, budget, db, ledger, notify, retry, runs
from .adapters import AdapterError, ErrorClass, StepContext
from .config import get_settings
from .ids import idempotency_key, now_iso, ulid
from .redaction import dump
from .templating import build_context, render_value
from .workflows import get as get_workflow

log = logging.getLogger("mise.worker")

WORKER_ID = f"{socket.gethostname()}-{os.getpid()}"

# A step is runnable when every dependency has *settled*. `skipped` counts:
# a step the client's service list ruled out is deliberately not run, and its
# dependents should not be held hostage to it.
_SETTLED = ("succeeded", "skipped")

# Which runs the worker will pick work up from. `waiting` belongs here and its
# absence was a bug caught by watching a real run: a run whose provisioning is
# done and whose only remaining steps are scheduled reminders becomes `waiting`,
# and a claim query that only looked at `pending`/`running` would never come
# back for it — the reminders would sit on the calendar forever, silently.
_ACTIVE_RUN_STATES = ("pending", "running", "waiting")

_CLAIM_QUERY = f"""
SELECT s.*
  FROM steps s
  JOIN runs r ON r.id = s.run_id
 WHERE s.status = 'pending'
   AND (s.next_attempt_at IS NULL OR s.next_attempt_at <= ?)
   AND r.status IN {_ACTIVE_RUN_STATES}
   AND NOT EXISTS (
         SELECT 1
           FROM json_each(s.depends_on_json) dep
           JOIN steps parent
             ON parent.run_id = s.run_id
            AND parent.step_key = dep.value
          WHERE parent.status NOT IN {_SETTLED}
       )
 ORDER BY s.run_id, s.position
 LIMIT ?
"""


async def run_forever(stop: asyncio.Event) -> None:
    settings = get_settings()
    interval = settings.worker_poll_interval_ms / 1000

    log.info("worker %s started (poll %sms)", WORKER_ID, settings.worker_poll_interval_ms)

    orphans = reclaim_orphans()
    if orphans:
        log.warning("reclaimed %d step(s) orphaned by a previous process", orphans)

    while not stop.is_set():
        try:
            reclaimed = reclaim_stale()
            if reclaimed:
                log.warning("reclaimed %d step(s) from a dead lease", reclaimed)

            claimed = claim_batch(settings.worker_batch_size)
            if claimed:
                # Steps with no dependency on each other should not be
                # serialised: Drive folder creation and Slack channel creation
                # have no reason to wait for one another.
                await asyncio.gather(*(execute(step) for step in claimed))
                for run_id in {step["run_id"] for step in claimed}:
                    runs.recompute_status(run_id)
        except Exception:
            log.exception("worker tick failed")

        _record_tick()

        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval)

    log.info("worker %s stopped", WORKER_ID)


def reclaim_orphans() -> int:
    """At boot, return every in-flight step to the queue.

    A step still marked `running` when the process starts was claimed by a
    process that no longer exists — this deployment runs exactly one worker
    (docs/adr/0003-sqlite-and-polling-worker.md), so there is nobody else it
    could belong to. Waiting out the lease instead would leave a killed run
    frozen for two minutes with no error to explain it.

    `reclaim_stale()` still exists for the case this cannot see: a second worker
    that dies while this one keeps running.
    """
    cursor = db.execute(
        """
        UPDATE steps
           SET status = 'pending', claimed_by = NULL, next_attempt_at = NULL
         WHERE status = 'running'
        """
    )
    return cursor.rowcount


def reclaim_stale() -> int:
    """Return steps whose worker died mid-execution to the ready queue.

    Without this, killing the process mid-run strands every in-flight step in
    `running` forever — the run simply stops, with no error to explain why.

    Reclaiming is safe precisely because the vendor call *may* have succeeded
    before the crash: the ledger catches the case where the result was recorded,
    and search-before-create catches the case where it wasn't.
    """
    cutoff = (
        datetime.now(timezone.utc) - timedelta(seconds=get_settings().worker_lease_seconds)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    cursor = db.execute(
        """
        UPDATE steps
           SET status = 'pending', claimed_by = NULL, next_attempt_at = NULL
         WHERE status = 'running' AND claimed_at IS NOT NULL AND claimed_at < ?
        """,
        (cutoff,),
    )
    return cursor.rowcount


def claim_batch(limit: int) -> list[dict]:
    """Atomically take ownership of ready steps.

    The conditional `AND status = 'pending'` on the UPDATE is what makes this
    safe with more than one worker: two workers can select the same row, but
    only one update will match.
    """
    claimed: list[dict] = []
    timestamp = now_iso()

    with db.transaction() as conn:
        candidates = conn.execute(_CLAIM_QUERY, (timestamp, limit)).fetchall()
        for row in candidates:
            cursor = conn.execute(
                """
                UPDATE steps
                   SET status = 'running', claimed_by = ?, claimed_at = ?,
                       started_at = COALESCE(started_at, ?)
                 WHERE id = ? AND status = 'pending'
                """,
                (WORKER_ID, timestamp, timestamp, row["id"]),
            )
            if cursor.rowcount:
                claimed.append(dict(row))

        if claimed:
            conn.execute(
                "UPDATE runs SET status = 'running', updated_at = ? WHERE id = ? AND status = 'pending'",
                (timestamp, claimed[0]["run_id"]),
            )

    return claimed


async def execute(step: dict) -> None:
    """Run one step: render inputs, call the adapter, record what happened."""
    run = db.query_one("SELECT * FROM runs WHERE id = ?", (step["run_id"],))
    payload = json.loads(run["payload_json"])

    try:
        inputs = _render_inputs(step, payload)
    except Exception as exc:  # noqa: BLE001 - jinja raises several unrelated types
        # A template that cannot be rendered will not render on the next
        # attempt either — this is a workflow bug, not a transient fault.
        _record_attempt(step, step["attempt"], {}, [], exc)
        await _dead_letter(step, run, {}, ErrorClass.TERMINAL, f"input rendering failed: {exc}")
        return

    key = idempotency_key(step["run_id"], step["step_key"], inputs)

    # The ledger is consulted before anything is sent. A hit means a previous
    # attempt of this exact step already created the object, so the correct
    # number of vendor calls to make now is zero.
    if existing := ledger.get(key):
        _succeed_from_ledger(step, key, inputs, existing)
        return

    if hold := budget.defer_seconds(step["adapter"]):
        _defer(step, hold, f"{step['adapter']} daily call budget nearly exhausted")
        return

    context = StepContext(
        run_id=step["run_id"],
        step_id=step["id"],
        step_key=step["step_key"],
        payload=payload,
        attempt=step["attempt"],
        max_attempts=step["max_attempts"],
    )

    attempt_no = step["attempt"]
    try:
        action = adapters.resolve(step["adapter"], step["action"])
        result = await action(inputs, context)
    except AdapterError as exc:
        _record_attempt(step, attempt_no, inputs, exc.calls, exc)
        await _handle_failure(step, run, inputs, exc)
        return
    except Exception as exc:
        log.exception("step %s crashed", step["step_key"])
        _record_attempt(step, attempt_no, inputs, [], exc)
        await _dead_letter(
            step, run, inputs, ErrorClass.TERMINAL, f"{type(exc).__name__}: {exc}"
        )
        return

    _record_attempt(step, attempt_no, inputs, result.calls, None)
    _succeed(step, key, inputs, result)


def _render_inputs(step: dict, payload: dict) -> dict:
    """Render this step's inputs against the payload and prior step outputs."""
    workflow = get_workflow(
        db.query_one("SELECT workflow FROM runs WHERE id = ?", (step["run_id"],))["workflow"]
    )
    definition = workflow.step(step["step_key"])

    rows = db.query(
        "SELECT step_key, output_json FROM steps WHERE run_id = ? AND status = 'succeeded'",
        (step["run_id"],),
    )
    outputs = {
        row["step_key"]: json.loads(row["output_json"]) if row["output_json"] else {}
        for row in rows
    }

    return render_value(definition.inputs, build_context(payload, outputs))


# ---------------------------------------------------------------- outcomes


def _succeed(step: dict, key: str, inputs: dict, result) -> None:
    """Persist the outcome and the ledger entry in one transaction.

    They must land together: a crash between them is exactly the gap that would
    let a replay create a second board (docs/05-reliability.md).
    """
    timestamp = now_iso()
    with db.transaction() as conn:
        if result.remote_id:
            ledger.record(
                conn,
                key,
                adapter=step["adapter"],
                resource_type=result.resource_type,
                remote_id=result.remote_id,
                output=result.output,
            )
        conn.execute(
            """
            UPDATE steps
               SET status = 'succeeded', idempotency_key = ?, inputs_json = ?,
                   output_json = ?, completed_at = ?, claimed_by = NULL,
                   error_class = NULL, error_message = NULL
             WHERE id = ?
            """,
            (key, dump(inputs), json.dumps(result.output, default=str), timestamp, step["id"]),
        )


def _succeed_from_ledger(step: dict, key: str, inputs: dict, ref: dict) -> None:
    """Complete a step from the ledger without calling the vendor at all."""
    timestamp = now_iso()
    db.execute(
        """
        UPDATE steps
           SET status = 'succeeded', idempotency_key = ?, inputs_json = ?,
               output_json = ?, completed_at = ?, claimed_by = NULL,
               error_class = NULL, error_message = NULL
         WHERE id = ?
        """,
        (key, dump(inputs), json.dumps(ref["output"], default=str), timestamp, step["id"]),
    )
    # Recorded as an attempt with no HTTP status so the timeline shows *why*
    # nothing was sent. A step that silently completes without a vendor call
    # looks like a bug to whoever is reading the dashboard.
    _record_attempt(
        step,
        step["attempt"],
        inputs,
        [],
        None,
        note={
            "short_circuit": "idempotency ledger hit — no vendor call made",
            "idempotency_key": key,
            "remote_id": ref["remote_id"],
            "originally_created_at": ref["created_at"],
        },
    )
    log.info(
        "step %s short-circuited on ledger (%s %s)",
        step["step_key"],
        ref["resource_type"],
        ref["remote_id"],
    )


async def _handle_failure(step: dict, run, inputs: dict, exc: AdapterError) -> None:
    decision = retry.decide(
        exc.error_class,
        attempt=step["attempt"],
        max_attempts=step["max_attempts"],
        retry_after=exc.retry_after,
        deferrals=step["rate_limit_deferrals"],
    )

    if decision.action == retry.DEAD_LETTER:
        await _dead_letter(step, run, inputs, exc.error_class, exc.message)
        return

    _reschedule(step, decision, exc)


def _reschedule(step: dict, decision, exc: AdapterError) -> None:
    """Put the step back on the queue with a delay.

    Status returns to `pending`, not `failed` — the run is still in progress.
    The error is kept on the row so the dashboard can show *why* a step is
    sitting in the future rather than leaving it looking merely slow.
    """
    when = (
        datetime.now(timezone.utc) + timedelta(seconds=decision.delay_seconds)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    db.execute(
        """
        UPDATE steps
           SET status = 'pending',
               next_attempt_at = ?,
               attempt = attempt + ?,
               rate_limit_deferrals = rate_limit_deferrals + ?,
               error_class = ?,
               error_message = ?,
               claimed_by = NULL
         WHERE id = ?
        """,
        (
            when,
            1 if decision.consumes_attempt else 0,
            0 if decision.consumes_attempt else 1,
            exc.error_class,
            exc.message[:1000],
            step["id"],
        ),
    )
    log.info(
        "step %s retrying in %.1fs (%s: %s)",
        step["step_key"],
        decision.delay_seconds,
        exc.error_class,
        decision.reason,
    )


def _defer(step: dict, seconds: float, reason: str) -> None:
    """Hold a step back without counting it as an attempt or a failure."""
    when = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    db.execute(
        """
        UPDATE steps
           SET status = 'pending', next_attempt_at = ?, claimed_by = NULL,
               error_class = NULL, error_message = ?
         WHERE id = ?
        """,
        (when, f"deferred: {reason}", step["id"]),
    )
    log.warning("step %s deferred %.0fs — %s", step["step_key"], seconds, reason)


async def _dead_letter(step: dict, run, inputs: dict, error_class: str, message: str) -> None:
    """Final state: the step is done trying and a human has to look.

    The run becomes `needs_attention` rather than `failed` — eight of nine steps
    may have succeeded, and the distinction changes what the human does next.
    """
    timestamp = now_iso()
    payload = {
        "workflow": run["workflow"],
        "run_id": run["id"],
        "step_key": step["step_key"],
        "adapter": step["adapter"],
        "action": step["action"],
        "attempt": step["attempt"],
        "inputs": inputs,
        "error_class": error_class,
        "error_message": message[:1000],
    }

    with db.transaction() as conn:
        conn.execute(
            """
            UPDATE steps
               SET status = 'failed', error_class = ?, error_message = ?,
                   attempt = attempt + 1, completed_at = ?, claimed_by = NULL,
                   next_attempt_at = NULL
             WHERE id = ?
            """,
            (error_class, message[:1000], timestamp, step["id"]),
        )
        conn.execute(
            """
            INSERT INTO dead_letters (id, run_id, step_id, reason, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (ulid(), run["id"], step["id"], error_class, dump(payload), timestamp),
        )

    log.warning("step %s dead-lettered (%s): %s", step["step_key"], error_class, message)

    await notify.alert(
        run_id=run["id"],
        step_id=step["id"],
        step_key=step["step_key"],
        subject=run["subject_ref"] or "",
        error_class=error_class,
        message=message,
    )


# ------------------------------------------------------------------ recording


def _record_attempt(
    step: dict, attempt_no: int, inputs: dict, calls, error, note: dict | None = None
) -> None:
    """One row per vendor exchange — the reason the dashboard can answer
    "what exactly did we send Monday when it 400'd" without redeploying."""
    timestamp = now_iso()
    rows = []
    calls = list(calls or [])

    for index, call in enumerate(calls):
        # Only the last call carries the error. One action can make several
        # calls — search, then create — and stamping the failure onto all of
        # them would tell the inspector that a search which returned 200 had
        # failed, which is exactly the kind of wrong that costs an hour.
        failed = error is not None and index == len(calls) - 1
        rows.append(
            (
                ulid(),
                step["id"],
                attempt_no,
                dump(call.request),
                call.response_status,
                dump(call.response_body),
                getattr(error, "error_class", None) if failed else None,
                str(error)[:1000] if failed else None,
                call.latency_ms,
                timestamp,
            )
        )

    if not rows:
        # Local adapters, ledger short-circuits, and pre-flight failures make no
        # HTTP call, but the attempt still has to be visible in the timeline.
        rows.append(
            (
                ulid(),
                step["id"],
                attempt_no,
                dump(note if note else {"inputs": inputs}),
                None,
                None,
                getattr(error, "error_class", None),
                str(error)[:1000] if error else None,
                0,
                timestamp,
            )
        )

    with db.transaction() as conn:
        conn.executemany(
            """
            INSERT INTO step_attempts
                (id, step_id, attempt_no, request_json, response_status,
                 response_json, error_class, error_message, latency_ms, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )


_last_tick = {"at": None}


def _record_tick() -> None:
    """A worker that has silently stopped claiming steps produces no errors at
    all — the only symptom is that nothing happens, which is indistinguishable
    from "no work to do" unless you measure it."""
    _last_tick["at"] = now_iso()


def last_tick_at() -> str | None:
    return _last_tick["at"]
