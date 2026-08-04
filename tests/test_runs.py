from __future__ import annotations

import pytest

from app import db, runs
from app.ids import idempotency_key
from app.runs import IntakeError


def _create(payload, event_id="evt-1"):
    return runs.create_run(
        "client_onboarding", payload, source="typeform", source_event_id=event_id
    )


def test_run_materialises_every_step(payload):
    run_id, duplicate = _create(payload)
    assert duplicate is False

    rows = db.query("SELECT status FROM steps WHERE run_id = ?", (run_id,))
    # Every step exists, including the ones deliberately not running and the
    # three document reminders that will not run for days.
    assert len(rows) == 21


def test_unpurchased_services_are_skipped_not_absent(payload):
    """"Why was there no ads task?" must be answerable from the run itself."""
    run_id, _ = _create(payload)

    statuses = {
        row["step_key"]: row["status"]
        for row in db.query("SELECT step_key, status FROM steps WHERE run_id = ?", (run_id,))
    }
    assert statuses["task_social"] == "pending"        # purchased
    assert statuses["task_photography"] == "pending"   # purchased
    assert statuses["task_ads"] == "skipped"           # not purchased, still visible
    assert statuses["task_website"] == "skipped"


def test_redelivery_is_a_no_op(payload):
    first, dup_first = _create(payload)
    second, dup_second = _create(payload)

    assert dup_first is False
    assert dup_second is True
    assert first == second
    assert db.query_one("SELECT COUNT(*) AS n FROM runs")["n"] == 1


def test_distinct_events_create_distinct_runs(payload):
    first, _ = _create(payload, event_id="evt-1")
    second, _ = _create(payload, event_id="evt-2")
    assert first != second


def test_payload_hash_dedupes_when_source_gives_no_event_id(payload):
    first, _ = runs.create_run("client_onboarding", payload, source="form", source_event_id=None)
    second, dup = runs.create_run("client_onboarding", payload, source="form", source_event_id=None)
    assert dup is True and first == second


def test_missing_required_input_is_rejected(payload):
    del payload["primary_contact_email"]
    with pytest.raises(IntakeError, match="primary_contact_email"):
        _create(payload)


def test_idempotency_key_is_deterministic():
    """Attempt 1 and attempt 4 of the same step must produce the same key —
    including when dict ordering differs between renders."""
    a = idempotency_key("run1", "monday_board", {"name": "X", "template_id": "1"})
    b = idempotency_key("run1", "monday_board", {"template_id": "1", "name": "X"})
    assert a == b

    assert a != idempotency_key("run2", "monday_board", {"name": "X", "template_id": "1"})
    assert a != idempotency_key("run1", "drive_folder", {"name": "X", "template_id": "1"})
    assert a != idempotency_key("run1", "monday_board", {"name": "Y", "template_id": "1"})


def test_run_status_reflects_step_outcomes(payload):
    run_id, _ = _create(payload)

    db.execute("UPDATE steps SET status = 'succeeded' WHERE run_id = ? AND status = 'pending'", (run_id,))
    assert runs.recompute_status(run_id) == "succeeded"

    db.execute(
        "UPDATE steps SET status = 'failed' WHERE run_id = ? AND step_key = 'task_social'",
        (run_id,),
    )
    # `needs_attention`, not `failed`: eight of nine steps provisioned fine and
    # that distinction changes what a human does next.
    assert runs.recompute_status(run_id) == "needs_attention"
