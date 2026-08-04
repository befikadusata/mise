"""Document collection, scheduled steps, and the second workflow.

Grouped in one file because they are one feature: the checklist is only useful
if it is chased, chasing is only possible if steps can be scheduled, and the
whole thing is only worth building once if a second workflow can reuse it
without touching `app/`.
"""

from __future__ import annotations

import pytest

from app import db, documents, runs, workflows
from app.adapters import StepContext
from app.adapters.local import open_collection, send_reminder
from app.config import get_settings
from app.ids import now_iso, ulid
from app.templating import _document_checklist_for
from app.workflows import WorkflowError, _parse

# ------------------------------------------------------------- the checklist


def test_a_client_is_only_chased_for_what_their_services_need():
    checklist = _document_checklist_for(["google_ads"])
    kinds = [doc["kind"] for doc in checklist]

    assert "signed_agreement" in kinds          # everyone
    assert "google_ads_access" in kinds         # they bought ads
    assert "website_admin_access" not in kinds  # they did not buy a website


def test_two_services_wanting_the_same_access_ask_for_it_once():
    """GBP management and listings management both need owner access. Asking
    twice is how a checklist teaches people to ignore it."""
    kinds = [
        doc["kind"]
        for doc in _document_checklist_for(["google_business_profile", "listings_management"])
    ]
    assert kinds.count("gbp_owner_access") == 1


def test_a_contractor_is_never_asked_for_an_i9():
    """The distinction that makes the checklist worth being data. A contractor
    filing a W-4 is a paperwork error with an accountant on the other end."""
    employee = [d["kind"] for d in _document_checklist_for(["full_time"], "employee")]
    contractor = [d["kind"] for d in _document_checklist_for(["contractor"], "employee")]

    assert {"i9", "w4"} <= set(employee)
    assert not {"i9", "w4"} & set(contractor)
    assert "w9" in contractor
    # Both are still people: the base list does not vary.
    assert "signed_offer" in employee and "signed_offer" in contractor


# ---------------------------------------------------------- scheduled steps


def test_after_days_must_be_a_number():
    """A string would sail through and only surface when intake tried to add it
    to a timestamp — by which point the run exists and the reminder does not."""
    definition = {
        "name": "t",
        "version": 1,
        "steps": [{"id": "a", "adapter": "d", "action": "x", "after_days": "soon"}],
    }
    with pytest.raises(WorkflowError, match="after_days"):
        _parse(definition, "t.yaml")


def test_a_reminder_is_not_claimable_before_its_day(payload):
    run_id, _ = runs.create_run(
        "client_onboarding", payload, source="test", source_event_id="sched-1"
    )
    row = db.query_one(
        "SELECT next_attempt_at, status FROM steps WHERE run_id = ? AND step_key = ?",
        (run_id, "remind_documents_d2"),
    )

    assert row["status"] == "pending"
    assert row["next_attempt_at"] > now_iso()

    from app.worker import claim_batch

    claimed = {step["step_key"] for step in claim_batch(50)}
    assert "remind_documents_d2" not in claimed
    # …while the ordinary steps of the same run are claimed immediately.
    assert "drive_folder" in claimed


def test_a_run_waiting_on_the_calendar_is_not_running(payload):
    """Nine days of `running` teaches an operator to ignore the word, which
    costs them the runs that really are stuck."""
    run_id, _ = runs.create_run(
        "client_onboarding", payload, source="test", source_event_id="sched-2"
    )
    db.execute(
        "UPDATE steps SET status = 'succeeded' WHERE run_id = ? AND next_attempt_at IS NULL",
        (run_id,),
    )
    assert runs.recompute_status(run_id) == "waiting"

    # A step parked on a *backoff* is a different thing: that run is recovering
    # from an error, not waiting on a date, and it must not read as calm.
    db.execute(
        "UPDATE steps SET status = 'pending', attempt = 1, error_class = 'retryable' "
        "WHERE run_id = ? AND step_key = 'remind_documents_d2'",
        (run_id,),
    )
    assert runs.recompute_status(run_id) == "running"


def test_a_waiting_run_is_still_worked_when_its_day_arrives(payload):
    """The bug this test exists for: introducing `waiting` as a run status made
    those runs invisible to the worker's claim query, so a reminder that came
    due would sit on the calendar forever and nothing would say so. Caught by
    watching a real run, not by a unit test — hence this one."""
    from app.worker import claim_batch

    run_id, _ = runs.create_run(
        "client_onboarding", payload, source="test", source_event_id="sched-3"
    )
    db.execute(
        "UPDATE steps SET status = 'succeeded' WHERE run_id = ? AND next_attempt_at IS NULL",
        (run_id,),
    )
    assert runs.recompute_status(run_id) == "waiting"

    # The day arrives.
    db.execute(
        "UPDATE steps SET next_attempt_at = '2000-01-01T00:00:00Z' "
        "WHERE run_id = ? AND step_key = 'remind_documents_d2'",
        (run_id,),
    )

    assert "remind_documents_d2" in {step["step_key"] for step in claim_batch(50)}


def test_the_scale_only_moves_the_clock_not_the_schedule(monkeypatch):
    """The demo compresses nine days into nine seconds by changing what a day
    is worth — not by writing a second, shorter schedule."""
    settings = get_settings()
    monkeypatch.setattr(settings, "schedule_day_seconds", 1.0)
    soon = runs.scheduled_at(9)
    monkeypatch.setattr(settings, "schedule_day_seconds", 86_400.0)
    later = runs.scheduled_at(9)

    assert soon < later


# --------------------------------------------------------------- the chase


def _collection(payload, event_id="doc-1") -> str:
    run_id, _ = runs.create_run(
        "client_onboarding", payload, source="test", source_event_id=event_id
    )
    return run_id


async def _open(run_id: str, checklist: list[dict]) -> None:
    await open_collection(
        {"checklist": checklist, "remind_on_days": [2, 5, 9]},
        StepContext(run_id=run_id, step_id="s", step_key="request_documents", payload={}),
    )


@pytest.mark.asyncio
async def test_a_reminder_that_is_not_sent_is_still_recorded(payload):
    """Skipping the step would leave no row, and "did we chase them on day 5?"
    would have no answer."""
    run_id = _collection(payload)
    await _open(run_id, [{"kind": "signed_agreement", "label": "Agreement", "required": True}])

    db.execute("UPDATE documents SET status = 'verified' WHERE run_id = ?", (run_id,))

    result = await send_reminder(
        {"to": "tony@example.com", "day": 5},
        StepContext(run_id=run_id, step_id="s", step_key="remind_documents_d5", payload={}),
    )

    assert result.output["sent"] is False
    assert "already in" in result.output["reason"]


@pytest.mark.asyncio
async def test_a_reminder_names_what_is_outstanding_and_counts_itself(payload):
    run_id = _collection(payload)
    await _open(
        run_id,
        [
            {"kind": "signed_agreement", "label": "Signed service agreement", "required": True},
            {"kind": "shoot_availability", "label": "Shoot dates", "required": False},
        ],
    )

    result = await send_reminder(
        {"to": "tony@example.com", "day": 2},
        StepContext(run_id=run_id, step_id="s", step_key="remind_documents_d2", payload={}),
    )

    assert result.output["sent"] is True
    # Required only: an optional document is offered, never chased.
    assert result.output["outstanding"] == ["Signed service agreement"]

    counts = {
        row["kind"]: row["reminders_sent"]
        for row in db.query("SELECT kind, reminders_sent FROM documents WHERE run_id = ?", (run_id,))
    }
    assert counts["signed_agreement"] == 1
    assert counts["shoot_availability"] == 0


@pytest.mark.asyncio
async def test_a_rejected_document_goes_back_on_the_chase_list(payload):
    """`rejected` is not a terminal state. A form signed on the wrong line is
    still a form we need."""
    run_id = _collection(payload)
    await _open(run_id, [{"kind": "w4", "label": "Form W-4", "required": True}])
    document_id = db.query_one("SELECT id FROM documents WHERE run_id = ?", (run_id,))["id"]

    db.execute(
        "UPDATE documents SET status = 'received', received_at = ? WHERE id = ?",
        (now_iso(), document_id),
    )
    assert documents.outstanding(run_id) == []

    documents.review(document_id, documents.REJECT, reviewer="sam", note="page 2 is unsigned")

    assert [doc["kind"] for doc in documents.outstanding(run_id)] == ["w4"]
    result = await send_reminder(
        {"to": "x@example.com", "day": 9},
        StepContext(run_id=run_id, step_id="s", step_key="remind_documents_d9", payload={}),
    )
    assert result.output["sent"] is True


@pytest.mark.asyncio
async def test_the_final_reminder_escalates_to_a_person(payload, monkeypatch):
    """Day 9 is not another nudge. Nine days of unanswered reminders is an
    account problem, and it goes to whoever can pick up the phone."""
    sent: list[dict] = []

    async def fake_chase(**kwargs):
        sent.append(kwargs)
        return "logged"

    monkeypatch.setattr("app.notify.chase", fake_chase)

    run_id = _collection(payload)
    await _open(run_id, [{"kind": "signed_agreement", "label": "Agreement", "required": True}])

    await send_reminder(
        {"to": "tony@example.com", "day": 9, "escalate": True, "subject": "Tony's Pizza"},
        StepContext(run_id=run_id, step_id="s", step_key="remind_documents_d9", payload={}),
    )

    assert len(sent) == 1
    assert sent[0]["day"] == 9
    assert sent[0]["documents"] == ["Agreement"]


# ------------------------------------------------------------- the sign-off


def _document(run_id: str, status: str = "received", **extra) -> str:
    document_id = ulid()
    db.execute(
        "INSERT INTO documents (id, run_id, kind, label, required, status, created_at) "
        "VALUES (?, ?, ?, ?, 1, ?, ?)",
        (document_id, run_id, extra.get("kind", "w4"), "Form W-4", status, now_iso()),
    )
    return document_id


def test_verifying_requires_a_persons_name(payload):
    """`verified_by` is never `system`, and an empty string is not a name."""
    document_id = _document(_collection(payload))

    with pytest.raises(documents.DocumentError, match="reviewer name"):
        documents.review(document_id, documents.VERIFY, reviewer="   ")

    verified = documents.review(document_id, documents.VERIFY, reviewer="Amelia")
    assert verified["status"] == "verified"
    assert verified["verified_by"] == "Amelia"


def test_nothing_can_be_verified_before_it_arrives(payload):
    document_id = _document(_collection(payload), status="pending")

    with pytest.raises(documents.DocumentError, match="nothing has been uploaded"):
        documents.review(document_id, documents.VERIFY, reviewer="Amelia")


@pytest.mark.asyncio
async def test_an_upload_with_nowhere_to_go_says_so(payload):
    """The Drive folder is the only place the bytes can live. If the step that
    creates it has not finished, the client must be told now — not left
    believing the file arrived."""
    document_id = _document(_collection(payload), status="pending")

    with pytest.raises(documents.DocumentError, match="hasn't been created yet"):
        await documents.receive(
            document_id, filename="w4.pdf", content=b"%PDF-1.4", content_type="application/pdf"
        )


# ------------------------------------------------------------- the upload


def test_the_upload_body_is_a_multipart_drive_would_accept():
    """The adapter builds this body by hand, so the mock parses it by hand. A
    mock that accepted anything would prove nothing about the request Google is
    going to see."""
    from fastapi.testclient import TestClient

    from app.adapters import drive
    from mock.server import app as mock_app

    body = drive._multipart(
        {"name": "w4 — signed.pdf", "parents": ["fld_1"]}, b"%PDF-1.4 ...", "application/pdf"
    )
    mock = TestClient(mock_app)

    created = mock.post(
        "/drive/upload/drive/v3/files",
        content=body,
        headers={"Content-Type": f"multipart/related; boundary={drive._BOUNDARY}"},
    )
    assert created.status_code == 200
    assert created.json()["name"] == "w4 — signed.pdf"
    assert created.json()["parents"] == ["fld_1"]
    # The bytes are counted, not kept: a mock vendor is not a filesystem.
    assert created.json()["size"] == len(b"%PDF-1.4 ...")

    rejected = mock.post(
        "/drive/upload/drive/v3/files",
        content=b"not multipart at all",
        headers={"Content-Type": "application/octet-stream"},
    )
    assert rejected.status_code == 400


@pytest.mark.asyncio
async def test_a_received_document_records_where_the_file_went(payload, monkeypatch):
    """Mise holds the reference; Drive holds the file. The row has to carry
    enough to find it again."""
    from app.adapters import drive
    from app.adapters.base import Result

    run_id = _collection(payload)
    document_id = _document(run_id, status="pending")
    db.execute(
        """
        UPDATE steps SET status = 'succeeded',
               output_json = '{"folder_id": "fld_root", "subfolders": {"Contracts": "fld_docs"}}'
         WHERE run_id = ? AND step_key = 'drive_folder'
        """,
        (run_id,),
    )

    seen: dict = {}

    async def fake_upload(inputs, ctx):
        seen.update(inputs)
        return Result(output={"file_id": "fil_1", "url": "https://drive.example/fil_1"})

    monkeypatch.setattr(drive, "upload_file", fake_upload)

    received = await documents.receive(
        document_id, filename="w4.pdf", content=b"%PDF", content_type="application/pdf"
    )

    assert received["status"] == "received"
    assert received["file_ref"] == "fil_1"
    assert received["file_name"] == "w4.pdf"
    assert received["file_url"] == "https://drive.example/fil_1"
    # Into the documents subfolder, not the root of the client's folder.
    assert seen["folder_id"] == "fld_docs"
    assert documents.outstanding(run_id) == []


# ------------------------------------------------------- the second workflow


def test_the_employee_workflow_uses_no_new_adapters_or_actions():
    """The claim this workflow exists to test: a structurally different flow is
    a YAML file, not a code change."""
    from app import adapters

    client_actions = {
        (step.adapter, step.action) for step in workflows.get("client_onboarding").steps
    }
    employee = workflows.get("employee_onboarding")

    for step in employee.steps:
        assert step.action in adapters.REGISTRY[step.adapter], step.id
        assert (step.adapter, step.action) in client_actions, step.id


def test_a_contractors_run_skips_the_employee_only_steps(hire):
    contractor = {**hire, "employment_type": "contractor"}
    run_id, _ = runs.create_run(
        "employee_onboarding", contractor, source="test", source_event_id="hire-1"
    )

    statuses = {
        row["step_key"]: row["status"]
        for row in db.query("SELECT step_key, status FROM steps WHERE run_id = ?", (run_id,))
    }
    assert statuses["task_equipment"] == "skipped"   # brings their own
    assert statuses["task_payroll"] == "skipped"     # invoices, not payroll
    assert statuses["task_buddy"] == "skipped"
    assert statuses["task_accounts"] == "pending"    # still needs an account


def test_the_same_event_id_in_two_workflows_is_two_runs(payload, hire):
    """Found by running two demos in the same second. "We have already processed
    this submission" is a claim about a submission *to something* — without the
    workflow in the dedupe key, a new hire silently becomes a duplicate of a
    restaurant."""
    client_run, _ = runs.create_run(
        "client_onboarding", payload, source="typeform", source_event_id="demo-1"
    )
    hire_run, duplicate = runs.create_run(
        "employee_onboarding", hire, source="typeform", source_event_id="demo-1"
    )

    assert duplicate is False
    assert hire_run != client_run

    # Redelivery of the *same* submission is still a no-op, which is the whole
    # point of the key.
    again, duplicate = runs.create_run(
        "employee_onboarding", hire, source="typeform", source_event_id="demo-1"
    )
    assert (again, duplicate) == (hire_run, True)


def test_the_hire_is_the_subject_of_their_own_run(hire):
    """`subject_ref` is what the dashboard and the alerts show. A run titled
    with a ULID is a run nobody can find during an incident."""
    run_id, _ = runs.create_run(
        "employee_onboarding", hire, source="test", source_event_id="hire-2"
    )
    row = db.query_one("SELECT subject_ref FROM runs WHERE id = ?", (run_id,))
    assert row["subject_ref"] == "Rosa Marin"


def test_both_workflows_chase_documents_the_same_way():
    """The chase is a property of collecting documents, not of who is being
    collected from. If these ever diverge, one of them was special-cased."""
    for name in ("client_onboarding", "employee_onboarding"):
        reminders = [s for s in workflows.get(name).steps if s.after_days is not None]
        assert [s.after_days for s in reminders] == [2, 5, 9], name
        assert all(s.internal for s in reminders), name
        assert all(s.adapter == "documents" for s in reminders), name
