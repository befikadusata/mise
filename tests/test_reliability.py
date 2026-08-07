"""Milestone 2: the ledger, the retry loop, the dead-letter queue, replay.

These drive the real worker against stub adapter actions. The adapters
themselves are covered by `test_adapters.py` and by the mock server; what is
under test here is the orchestrator's behaviour when a vendor misbehaves.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app import adapters, budget, db, notify, replay, runs, worker
from app.adapters.base import AdapterError, Call, ErrorClass, Result


def _run(payload, event_id="evt-reliability") -> str:
    run_id, _ = runs.create_run(
        "client_onboarding", payload, source="typeform", source_event_id=event_id
    )
    return run_id


def _step(run_id: str, key: str) -> dict:
    return dict(
        db.query_one(
            "SELECT * FROM steps WHERE run_id = ? AND step_key = ?", (run_id, key)
        )
    )


def _fail_with(monkeypatch, error: AdapterError):
    async def action(inputs, ctx):
        raise error

    monkeypatch.setattr(adapters, "resolve", lambda adapter, name: action)


@pytest.fixture(autouse=True)
def _fresh_cooldowns():
    """Alert suppression is process-wide state; don't let it leak between tests."""
    notify.reset_cooldowns()


@pytest.fixture
def alerts(monkeypatch):
    """Capture alerts instead of letting them reach the (log) driver.

    Requested explicitly rather than applied everywhere: patching `notify.alert`
    globally would also replace the function the cooldown test is exercising.
    """
    sent: list[dict] = []

    async def capture(**kwargs):
        sent.append(kwargs)
        return "test"

    monkeypatch.setattr(notify, "alert", capture)
    return sent


# --------------------------------------------------------------- retry loop


def test_a_transient_failure_is_rescheduled_not_failed(payload, monkeypatch):
    run_id = _run(payload)
    _fail_with(monkeypatch, AdapterError(ErrorClass.RETRYABLE, "HTTP 503"))

    asyncio.run(worker.execute(_step(run_id, "drive_folder")))

    row = _step(run_id, "drive_folder")
    assert row["status"] == "pending"
    assert row["next_attempt_at"] is not None
    assert row["attempt"] == 1
    # The error stays on the row: a step sitting in the future should not look
    # merely slow in the dashboard.
    assert row["error_class"] == ErrorClass.RETRYABLE
    assert db.query_one("SELECT COUNT(*) AS n FROM dead_letters")["n"] == 0


def test_the_attempt_ceiling_ends_in_the_dead_letter_queue(payload, monkeypatch, alerts):
    run_id = _run(payload)
    step = _step(run_id, "drive_folder")
    db.execute("UPDATE steps SET attempt = 4, max_attempts = 5 WHERE id = ?", (step["id"],))
    _fail_with(monkeypatch, AdapterError(ErrorClass.RETRYABLE, "HTTP 503"))

    asyncio.run(worker.execute(_step(run_id, "drive_folder")))

    assert _step(run_id, "drive_folder")["status"] == "failed"
    assert db.query_one("SELECT COUNT(*) AS n FROM dead_letters")["n"] == 1
    assert alerts, "a dead letter must alert someone"
    assert alerts[0]["error_class"] == ErrorClass.RETRYABLE


def test_a_terminal_failure_never_retries(payload, monkeypatch):
    run_id = _run(payload)
    _fail_with(monkeypatch, AdapterError(ErrorClass.TERMINAL, "column 'text99' does not exist"))

    asyncio.run(worker.execute(_step(run_id, "drive_folder")))

    row = _step(run_id, "drive_folder")
    assert row["status"] == "failed"
    assert row["next_attempt_at"] is None
    assert db.query_one("SELECT COUNT(*) AS n FROM dead_letters")["n"] == 1


def test_a_rate_limit_defers_without_spending_an_attempt(payload, monkeypatch):
    run_id = _run(payload)
    _fail_with(
        monkeypatch,
        AdapterError(ErrorClass.RATE_LIMITED, "complexity exhausted", retry_after=1),
    )

    asyncio.run(worker.execute(_step(run_id, "drive_folder")))

    row = _step(run_id, "drive_folder")
    assert row["status"] == "pending"
    assert row["attempt"] == 0
    assert row["rate_limit_deferrals"] == 1


def test_the_dead_letter_carries_everything_needed_to_replay(payload, monkeypatch):
    run_id = _run(payload)
    _fail_with(monkeypatch, AdapterError(ErrorClass.TERMINAL, "nope"))

    asyncio.run(worker.execute(_step(run_id, "drive_folder")))

    row = db.query_one("SELECT * FROM dead_letters WHERE run_id = ?", (run_id,))
    stored = json.loads(row["payload_json"])
    assert stored["step_key"] == "drive_folder"
    assert stored["adapter"] == "drive"
    assert stored["inputs"]["name"]


def test_an_unrenderable_input_is_terminal_not_retried(payload, monkeypatch):
    """A template that cannot render will not render on the next attempt."""
    run_id = _run(payload)
    monkeypatch.setattr(
        worker, "_render_inputs", lambda step, p: (_ for _ in ()).throw(KeyError("nope"))
    )

    asyncio.run(worker.execute(_step(run_id, "drive_folder")))
    assert _step(run_id, "drive_folder")["status"] == "failed"


# ------------------------------------------------------------------- ledger


def test_the_ledger_short_circuits_a_replayed_create(payload, monkeypatch):
    """The heart of the whole design: replay must not create a second folder."""
    run_id = _run(payload)
    calls: list[dict] = []

    async def create(inputs, ctx):
        calls.append(inputs)
        return Result(
            output={"folder_id": "fld_1", "subfolders": {"01 Brand": "fld_2"}},
            remote_id="fld_1",
            resource_type="folder",
        )

    monkeypatch.setattr(adapters, "resolve", lambda adapter, name: create)

    asyncio.run(worker.execute(_step(run_id, "drive_folder")))
    assert len(calls) == 1

    replay.retry_step(_step(run_id, "drive_folder")["id"])
    asyncio.run(worker.execute(_step(run_id, "drive_folder")))

    assert len(calls) == 1, "the vendor was called a second time on replay"

    row = _step(run_id, "drive_folder")
    assert row["status"] == "succeeded"
    # The dependents template against this; a short-circuit that returned only
    # an id would break every step downstream.
    output = json.loads(row["output_json"])
    assert output["subfolders"] == {"01 Brand": "fld_2"}


def test_the_short_circuit_is_visible_in_the_timeline(payload, monkeypatch):
    """A step that completes without a vendor call looks like a bug unless the
    dashboard can show why nothing was sent."""
    run_id = _run(payload)

    async def create(inputs, ctx):
        return Result(output={"folder_id": "fld_1"}, remote_id="fld_1", resource_type="folder")

    monkeypatch.setattr(adapters, "resolve", lambda adapter, name: create)
    asyncio.run(worker.execute(_step(run_id, "drive_folder")))
    replay.retry_step(_step(run_id, "drive_folder")["id"])
    asyncio.run(worker.execute(_step(run_id, "drive_folder")))

    attempts = db.query(
        "SELECT request_json FROM step_attempts WHERE step_id = ?",
        (_step(run_id, "drive_folder")["id"],),
    )
    assert any("short_circuit" in row["request_json"] for row in attempts)


def test_actions_that_create_nothing_are_simply_re_executed(payload, monkeypatch):
    """Posting a message twice is cheap; provisioning twice is not. Only
    creates go in the ledger."""
    run_id = _run(payload)
    calls: list[dict] = []

    async def post(inputs, ctx):
        calls.append(inputs)
        return Result(output={"ts": "1.0"})  # no remote_id

    monkeypatch.setattr(adapters, "resolve", lambda adapter, name: post)

    asyncio.run(worker.execute(_step(run_id, "welcome_sequence")))
    replay.retry_step(_step(run_id, "welcome_sequence")["id"])
    asyncio.run(worker.execute(_step(run_id, "welcome_sequence")))

    assert len(calls) == 2
    assert db.query_one("SELECT COUNT(*) AS n FROM remote_refs")["n"] == 0


# ------------------------------------------------------------ crash recovery


def test_orphaned_steps_are_reclaimed_at_boot(payload):
    """Kill the process mid-run and the run must not freeze in `running`."""
    run_id = _run(payload)
    db.execute(
        "UPDATE steps SET status = 'running', claimed_by = 'dead-worker', claimed_at = ? "
        "WHERE run_id = ? AND step_key = 'drive_folder'",
        ("2020-01-01T00:00:00Z", run_id),
    )

    assert worker.reclaim_orphans() == 1
    row = _step(run_id, "drive_folder")
    assert row["status"] == "pending"
    assert row["claimed_by"] is None


def test_a_live_lease_is_left_alone(payload):
    run_id = _run(payload)
    from app.ids import now_iso

    db.execute(
        "UPDATE steps SET status = 'running', claimed_at = ? WHERE run_id = ? AND step_key = 'drive_folder'",
        (now_iso(), run_id),
    )
    assert worker.reclaim_stale() == 0


# ------------------------------------------------------------------- replay


def test_replay_all_resets_successful_steps_too(payload):
    run_id = _run(payload)
    db.execute(
        "UPDATE steps SET status = 'succeeded', output_json = '{}' WHERE run_id = ? AND status = 'pending'",
        (run_id,),
    )

    result = replay.replay_run(run_id, "all")
    assert "drive_folder" in result["steps_reset"]
    assert _step(run_id, "drive_folder")["status"] == "pending"


def test_replay_never_resurrects_a_skipped_step(payload):
    """The `when:` verdict was made against this same payload and still holds —
    replay must not start provisioning services the client never bought."""
    run_id = _run(payload)
    db.execute(
        "UPDATE steps SET status = 'succeeded' WHERE run_id = ? AND status = 'pending'",
        (run_id,),
    )

    result = replay.replay_run(run_id, "all")
    assert "task_ads" not in result["steps_reset"]
    assert _step(run_id, "task_ads")["status"] == "skipped"


def test_replay_closes_the_open_dead_letters(payload, monkeypatch):
    run_id = _run(payload)
    _fail_with(monkeypatch, AdapterError(ErrorClass.TERMINAL, "nope"))
    asyncio.run(worker.execute(_step(run_id, "drive_folder")))

    replay.replay_run(run_id, "failed")

    open_dlq = db.query_one(
        "SELECT COUNT(*) AS n FROM dead_letters WHERE run_id = ? AND resolved_at IS NULL",
        (run_id,),
    )
    assert open_dlq["n"] == 0


def test_replaying_a_clean_run_is_rejected(payload):
    run_id = _run(payload)
    with pytest.raises(replay.ReplayError):
        replay.replay_run(run_id, "failed")


# ------------------------------------------------------------- rate budget


def test_budget_defers_before_the_daily_allowance_is_gone():
    """Deferring 20 minutes beats burning the last of the day's quota and
    blocking every other client's automation."""
    assert budget.defer_seconds("monday") is None

    budget.record("monday", calls=950)  # limit 1000, reserve 10%
    assert budget.defer_seconds("monday") == pytest.approx(60.0)


def test_the_complexity_dimension_is_enforced_and_not_merely_watched():
    """Monday's limit has two halves and a search-before-create spends the
    complexity half far faster than the call half. Measuring one and enforcing
    the other would be a two-dimensional budget in the docstring only."""
    assert budget.defer_seconds("monday") is None

    budget.record("monday", calls=1, complexity=950_000)  # limit 1M, reserve 10%
    assert budget.defer_seconds("monday") == pytest.approx(60.0)


def test_an_adapter_with_no_published_limit_is_never_deferred():
    budget.record("slack", calls=100_000)
    assert budget.defer_seconds("slack") is None


def test_budget_snapshot_reports_what_is_left():
    budget.record("monday", calls=4, complexity=120)
    snapshot = budget.snapshot("monday")
    assert snapshot["calls_today"] == 4
    assert snapshot["complexity_this_minute"] == 120
    assert snapshot["daily_calls_remaining"] == 996
    assert snapshot["complexity_remaining_this_minute"] == 1_000_000 - 120


def test_a_budgeted_step_is_held_back_rather_than_attempted(payload, monkeypatch):
    run_id = _run(payload)
    budget.record("monday", calls=1000)

    called = []

    async def action(inputs, ctx):
        called.append(1)
        return Result(output={})

    monkeypatch.setattr(adapters, "resolve", lambda adapter, name: action)
    asyncio.run(worker.execute(_step(run_id, "monday_board")))

    assert not called, "the vendor was called with no budget left"
    row = _step(run_id, "monday_board")
    assert row["status"] == "pending"
    assert row["attempt"] == 0  # a deferral is not a failure
    assert row["next_attempt_at"] is not None


# ---------------------------------------------------------------- alerting


def test_repeat_alerts_are_suppressed_within_the_cooldown():
    """An alerting system that floods during an incident is one people mute —
    which turns the next real alert into silence."""
    notify.reset_cooldowns()
    args = {
        "run_id": "r1", "step_id": "s1", "step_key": "monday_board",
        "subject": "Tony's", "error_class": "terminal", "message": "boom",
    }

    assert asyncio.run(notify.alert(**args)) == "log"
    assert asyncio.run(notify.alert(**args)) == "suppressed"
    # A *different* failure on the same step is still worth knowing about.
    assert asyncio.run(notify.alert(**{**args, "error_class": "auth"})) == "log"


def test_only_the_call_that_failed_is_marked_failed(payload, monkeypatch):
    """One action can make several calls — search, then create. Stamping the
    failure onto all of them tells the inspector that a search which returned
    200 had failed, which is the kind of wrong that costs an hour."""
    run_id = _run(payload)

    error = AdapterError(ErrorClass.TERMINAL, "Column 'text99' does not exist")
    error.calls = [
        Call(request={"method": "POST", "url": "/monday", "op": "search"},
             response_status=200, response_body={"data": {"boards": []}}, latency_ms=12),
        Call(request={"method": "POST", "url": "/monday", "op": "create"},
             response_status=200, response_body={"errors": [{"message": "boom"}]}, latency_ms=9),
    ]
    _fail_with(monkeypatch, error)

    asyncio.run(worker.execute(_step(run_id, "drive_folder")))

    rows = db.query(
        "SELECT request_json, error_class FROM step_attempts WHERE step_id = ? "
        "ORDER BY rowid",
        (_step(run_id, "drive_folder")["id"],),
    )
    assert len(rows) == 2
    assert rows[0]["error_class"] is None      # the search returned 200 and was fine
    assert rows[1]["error_class"] == ErrorClass.TERMINAL
