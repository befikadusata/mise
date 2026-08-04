"""The dashboard.

Rendering tests are usually low value — they assert that a template contains the
string it obviously contains. These don't: each one covers a property the
dashboard is *for*. Does it escape a hostile client name, does it show a skipped
step's reason rather than hiding it, does the retry button work without
JavaScript, and does the client-facing view leak operator internals.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import db, redaction, runs
from app.ids import now_iso, ulid
from app.main import app

# No `with` block: the lifespan (and therefore the background worker) stays
# down, so these tests exercise rendering against a database they control
# completely rather than racing a worker that is executing the same steps.
client = TestClient(app)


def _run(payload, event_id="evt-dash") -> str:
    run_id, _ = runs.create_run(
        "client_onboarding", payload, source="typeform", source_event_id=event_id
    )
    return run_id


def _settle(run_id: str, status: str = "succeeded") -> None:
    db.execute(
        "UPDATE steps SET status = ?, started_at = ?, completed_at = ? "
        "WHERE run_id = ? AND status = 'pending'",
        (status, now_iso(), now_iso(), run_id),
    )
    db.execute("UPDATE runs SET status = 'succeeded' WHERE id = ?", (run_id,))


def _step(run_id: str, step_key: str) -> dict:
    return dict(
        db.query_one(
            "SELECT * FROM steps WHERE run_id = ? AND step_key = ?", (run_id, step_key)
        )
    )


# ------------------------------------------------------------------ run list


def test_the_run_list_shows_every_run_with_its_progress(payload):
    run_id = _run(payload)
    page = client.get("/")

    assert page.status_code == 200
    assert "Tony&#39;s Pizza &amp; Grill" in page.text

    # This client bought two of twelve services, so ten steps were never going
    # to run. Skipped steps are out of the denominator — "0/18" would read as a
    # stalled onboarding rather than one that has just started.
    skipped = db.query_one(
        "SELECT COUNT(*) AS n FROM steps WHERE run_id = ? AND status = 'skipped'",
        (run_id,),
    )["n"]
    assert skipped == 10
    assert f"0/{21 - skipped}" in page.text


def test_a_hostile_client_name_is_escaped_not_executed(payload):
    """Every string on this page arrives from a webhook payload or a vendor
    response. Autoescaping is the only thing standing between those and the
    operator's browser."""
    payload = {**payload, "client_name": "<script>alert('xss')</script>"}
    run_id = _run(payload)

    for url in ("/", f"/runs/{run_id}", f"/onboarding/{run_id}"):
        page = client.get(url)
        assert "<script>alert" not in page.text, url
        assert "&lt;script&gt;alert" in page.text, url


def test_the_dashboard_and_the_api_report_the_same_numbers(payload):
    """Both read through `app.reads`. If that ever forks, this fails — which is
    the point: an ops page that disagrees with the API is worse than no page."""
    run_id = _run(payload)
    _settle(run_id)

    api = client.get("/api/runs").json()["runs"][0]
    page = client.get("/").text

    done = api["steps_succeeded"]
    total = api["steps_total"] - api["steps_skipped"]
    assert f"{done}/{total}" in page


def test_an_unknown_run_is_a_404_not_a_stack_trace():
    assert client.get("/runs/nope").status_code == 404
    assert client.get("/onboarding/nope").status_code == 404


# --------------------------------------------------------------- run detail


def test_a_skipped_step_is_shown_with_the_condition_that_skipped_it(payload):
    """"Why was there no ads task?" is a real support question, and the
    dashboard is where it gets answered."""
    run_id = _run(payload)
    page = client.get(f"/runs/{run_id}").text

    assert "task_ads" in page
    assert "was false" in page
    assert "&#39;google_ads&#39; in services" in page


def test_steps_carry_their_plain_language_label(payload):
    run_id = _run(payload)
    page = client.get(f"/runs/{run_id}").text

    assert "Client folder in Google Drive" in page


def test_the_inspector_shows_what_was_sent_without_the_credential(payload):
    """The request body is redacted on write, so the page cannot leak a token it
    was never given. This walks the real path — `redaction.dump` — rather than
    trusting a hand-written fixture to be representative."""
    run_id = _run(payload)
    step = _step(run_id, "monday_board")

    request = {
        "method": "POST",
        "url": "https://api.monday.com/v2",
        "headers": {"Authorization": "Bearer super-secret-token-value"},
        "json": {"query": "mutation { create_board (board_name: \"Tony's\") }"},
    }
    db.execute(
        "INSERT INTO step_attempts (id, step_id, attempt_no, request_json, "
        "response_status, response_json, latency_ms, created_at) "
        "VALUES (?, ?, 0, ?, 200, ?, 41, ?)",
        (ulid(), step["id"], redaction.dump(request), redaction.dump({"ok": True}), now_iso()),
    )

    page = client.get(f"/runs/{run_id}").text

    assert "super-secret-token-value" not in page
    assert "***" in page
    assert "api.monday.com" in page  # the useful half is still there


def test_a_failed_step_shows_its_error_and_offers_a_retry(payload):
    run_id = _run(payload)
    step = _step(run_id, "monday_board")
    db.execute(
        "UPDATE steps SET status = 'failed', error_class = 'terminal', "
        "error_message = 'board name already taken' WHERE id = ?",
        (step["id"],),
    )

    page = client.get(f"/runs/{run_id}").text

    assert "board name already taken" in page
    assert f'action="/steps/{step["id"]}/retry"' in page


# ------------------------------------------------------------------ actions


def test_retry_is_a_form_post_that_works_without_javascript(payload):
    """A control that only exists in JavaScript is missing exactly when the page
    is being loaded over a bad connection at 11pm."""
    run_id = _run(payload)
    step = _step(run_id, "monday_board")
    db.execute("UPDATE steps SET status = 'failed' WHERE id = ?", (step["id"],))

    response = client.post(f"/steps/{step['id']}/retry", follow_redirects=False)

    assert response.status_code == 303  # See Other: a refresh won't re-submit
    assert response.headers["location"].startswith(f"/runs/{run_id}?flash=")
    assert _step(run_id, "monday_board")["status"] == "pending"


def test_a_refused_replay_is_a_message_not_an_error_page(payload):
    """"This run has nothing failed to replay" is the answer to the operator's
    question, not a 400."""
    run_id = _run(payload)

    response = client.post(f"/runs/{run_id}/replay", follow_redirects=False)

    assert response.status_code == 303
    assert "Replay%20refused" in response.headers["location"]


def test_replay_all_resets_the_successful_steps_too(payload):
    run_id = _run(payload)
    _settle(run_id)

    response = client.post(f"/runs/{run_id}/replay?mode=all", follow_redirects=False)

    assert response.status_code == 303
    # `skipped` is never reset: the `when:` verdict still holds, and replaying
    # must not start provisioning services the client never bought.
    statuses = {
        row["step_key"]: row["status"]
        for row in db.query("SELECT step_key, status FROM steps WHERE run_id = ?", (run_id,))
    }
    assert statuses["monday_board"] == "pending"
    assert statuses["task_ads"] == "skipped"


# --------------------------------------------------------------- live update


def test_an_unfinished_run_asks_the_browser_to_poll(payload):
    run_id = _run(payload)
    assert 'data-poll="3000"' in client.get(f"/runs/{run_id}").text


def test_a_settled_run_stops_polling(payload):
    """A finished run that refreshes every three seconds forever is how a
    free-tier instance spends its budget on nothing."""
    run_id = _run(payload)
    _settle(run_id)

    page = client.get(f"/runs/{run_id}").text
    assert "data-poll" not in page
    assert "not polling" in page


def test_a_run_whose_only_open_work_is_scheduled_stops_polling_too(payload):
    """Three document reminders spread over nine days will change this page —
    just not within any number of three-second refreshes."""
    run_id = _run(payload)
    db.execute(
        "UPDATE steps SET status = 'succeeded' WHERE run_id = ? AND next_attempt_at IS NULL",
        (run_id,),
    )

    page = client.get(f"/runs/{run_id}").text
    assert "data-poll" not in page
    assert "data-poll" not in client.get("/").text  # and neither does the run list
    # The steps are still there and still pending — this is not the page hiding
    # them, it is the page not spinning for them.
    assert "remind_documents_d9" in page


# ------------------------------------------------------------------ tracker


def test_the_client_view_hides_operator_internals(payload):
    run_id = _run(payload)
    step = _step(run_id, "monday_board")
    db.execute(
        "UPDATE steps SET status = 'failed', error_class = 'auth', "
        "error_message = 'invalid Monday API token' WHERE id = ?",
        (step["id"],),
    )

    page = client.get(f"/onboarding/{run_id}").text

    assert "invalid Monday API token" not in page
    assert "monday.create_board_from_template" not in page
    assert "idempotency" not in page
    assert "our team is on it" in page


def test_the_client_view_omits_services_they_did_not_buy(payload):
    """A greyed-out "Google Ads" line invites a question the client shouldn't
    have to ask. Skipped steps are absent here, not dimmed."""
    page = client.get(f"/onboarding/{_run(payload)}").text

    assert "Google Ads campaign structure" not in page
    assert "Food photography session booked" in page  # purchased


def test_the_client_view_lists_outstanding_required_documents(payload):
    run_id = _run(payload)
    for kind, label, required, status in (
        ("signed_agreement", "Signed service agreement", 1, "pending"),
        ("brand_assets", "Logo files and brand guidelines", 1, "received"),
        ("shoot_availability", "Available dates for the shoot", 0, "pending"),
    ):
        db.execute(
            "INSERT INTO documents (id, run_id, kind, label, required, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ulid(), run_id, kind, label, required, status, now_iso()),
        )

    page = client.get(f"/onboarding/{run_id}").text

    assert "Signed service agreement" in page       # required and outstanding
    assert "Available dates for the shoot" in page  # optional, listed separately

    # What has already arrived is shown too, under its own heading. A client who
    # sent something last week and sees no acknowledgement of it sends it again.
    before, _, after = page.partition("What we have")
    assert "Logo files" in after
    assert "Logo files" not in before


def test_a_reminder_step_is_absent_from_the_client_view(payload):
    """A chase sequence is something we do *to* them. Counting it towards their
    progress would tell a client who has sent everything that they are
    two-thirds done and waiting on us."""
    run_id = _run(payload)

    tracker = client.get(f"/onboarding/{run_id}").text
    operator = client.get(f"/runs/{run_id}").text

    assert "First document reminder" not in tracker
    assert "remind_documents_d2" not in tracker
    assert "remind_documents_d2" in operator  # real work, in the operator's timeline


def _document(run_id: str, status: str = "pending") -> str:
    document_id = ulid()
    db.execute(
        "INSERT INTO documents (id, run_id, kind, label, required, status, created_at) "
        "VALUES (?, ?, 'w4', 'Form W-4', 1, ?, ?)",
        (document_id, run_id, status, now_iso()),
    )
    return document_id


def test_uploading_is_a_form_post_that_works_without_javascript(payload, monkeypatch):
    """The one thing this page asks of the person reading it. If it needs JS to
    have loaded, it does not work on the connection it will be used on."""
    from app.adapters import drive
    from app.adapters.base import Result

    run_id = _run(payload)
    document_id = _document(run_id)
    db.execute(
        "UPDATE steps SET status = 'succeeded', "
        "output_json = '{\"folder_id\": \"fld_1\"}' "
        "WHERE run_id = ? AND step_key = 'drive_folder'",
        (run_id,),
    )

    async def fake_upload(inputs, ctx):
        return Result(output={"file_id": "fil_9", "url": "https://drive.example/fil_9"})

    monkeypatch.setattr(drive, "upload_file", fake_upload)

    page = client.get(f"/onboarding/{run_id}").text
    assert f'action="/onboarding/{run_id}/documents/{document_id}"' in page
    assert 'enctype="multipart/form-data"' in page

    posted = client.post(
        f"/onboarding/{run_id}/documents/{document_id}",
        files={"file": ("w4.pdf", b"%PDF-1.4", "application/pdf")},
        follow_redirects=False,
    )
    # Redirect, not a rendered result: a refresh must not re-send the file.
    assert posted.status_code == 303
    assert posted.headers["location"].startswith(f"/onboarding/{run_id}?flash=")

    row = db.query_one("SELECT status, file_ref FROM documents WHERE id = ?", (document_id,))
    assert row["status"] == "received"
    assert row["file_ref"] == "fil_9"


def test_an_upload_that_cannot_be_stored_returns_the_client_to_their_own_page(payload):
    """No Drive folder yet, so there is nowhere for the bytes to go. The client
    must be told — and must not be dropped onto the operator view to find out."""
    run_id = _run(payload)
    document_id = _document(run_id)

    posted = client.post(
        f"/onboarding/{run_id}/documents/{document_id}",
        files={"file": ("w4.pdf", b"%PDF-1.4", "application/pdf")},
        follow_redirects=False,
    )

    assert posted.status_code == 303
    assert posted.headers["location"].startswith(f"/onboarding/{run_id}?flash=")
    assert "runs/" not in posted.headers["location"]
    assert db.query_one("SELECT status FROM documents WHERE id = ?", (document_id,))["status"] == "pending"


def test_sending_a_document_back_needs_a_name_and_keeps_it_on_the_list(payload):
    run_id = _run(payload)
    document_id = _document(run_id, status="received")

    refused = client.post(
        f"/documents/{document_id}/review",
        data={"action": "verify", "reviewer": ""},
        follow_redirects=False,
    )
    assert "reviewer%20name%20is%20required" in refused.headers["location"]
    assert db.query_one("SELECT status FROM documents WHERE id = ?", (document_id,))["status"] == "received"

    client.post(
        f"/documents/{document_id}/review",
        data={"action": "reject", "reviewer": "Sam", "note": "page 2 is unsigned"},
        follow_redirects=False,
    )
    row = db.query_one("SELECT status, review_note, verified_by FROM documents WHERE id = ?", (document_id,))
    assert row["status"] == "rejected"
    assert row["verified_by"] == "Sam"

    # And the client is told why, because "rejected" with no reason produces the
    # same wrong document twice.
    assert "page 2 is unsigned" in client.get(f"/onboarding/{run_id}").text


@pytest.mark.parametrize("path", ["/", "/reports", "/metrics", "/health"])
def test_the_shell_renders_with_no_data_at_all(path):
    """A clean clone opens the dashboard before sending anything to it."""
    assert client.get(path).status_code == 200


# ----------------------------------------------------------- report review


def _report(status: str = "needs_review", **overrides) -> str:
    report_id = ulid()
    fields = {
        "client_name": "Tony's Pizza & Grill",
        "output_text": "## Recap\n\nYou were seen 9,400 times.\n\n"
                       "## Recommendations\n\n- a\n- b\n- c\n",
        "input_metrics_json": json.dumps(
            [{"key": "gbp_views", "label": "Google Business Profile views",
              "value": 9400, "display": "9,400", "source": "gbp_api",
              "validated_by": "amelia@rmg.example"}]
        ),
        "validation_json": json.dumps({"ok": True, "flags": [], "stats": {}}),
        **overrides,
    }
    db.execute(
        f"""
        INSERT INTO reports (id, client_id, period, status, created_at,
                             {', '.join(fields)})
        VALUES (?, 'tonys-pizza', '2026-07', ?, ?, {', '.join('?' * len(fields))})
        """,
        (report_id, status, now_iso(), *fields.values()),
    )
    return report_id


def test_the_review_screen_shows_the_metrics_beside_the_draft():
    """Approving without the inputs in view is approving the model's honesty."""
    page = client.get(f"/reports/{_report()}").text

    assert "You were seen 9,400 times" in page
    assert "Google Business Profile views" in page
    assert "amelia@rmg.example" in page  # who validated the number


def test_a_flagged_draft_shows_the_flag_and_still_shows_the_draft():
    report_id = _report(
        "flagged",
        validation_json=json.dumps(
            {
                "ok": False,
                "flags": [
                    {
                        "code": "unsupported_number",
                        "message": "“512” does not appear in the supplied metrics",
                        "evidence": "We gained 512 new followers.",
                    }
                ],
                "stats": {},
            }
        ),
    )
    page = client.get(f"/reports/{report_id}").text

    assert "does not appear in the supplied metrics" in page
    assert "We gained 512 new followers." in page
    # Flagged, not discarded: hiding it would defeat the whole check.
    assert "You were seen 9,400 times" in page


def test_a_blocked_report_explains_itself_and_offers_no_draft():
    report_id = _report(
        "blocked",
        output_text=None,
        validation_json=json.dumps(
            {"ok": False,
             "flags": [{"code": "missing_metric", "message": "no value for email_open_rate"}],
             "stats": {}},
        ),
    )
    page = client.get(f"/reports/{report_id}").text

    assert "Refused to generate" in page
    assert "email_open_rate" in page
    assert "Approve" not in page


def test_approving_is_a_form_post_that_works_without_javascript():
    report_id = _report()
    response = client.post(
        f"/reports/{report_id}/review",
        content="action=approve&reviewer=Amelia&text=Edited+recap+text",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    row = db.query_one("SELECT * FROM reports WHERE id = ?", (report_id,))
    assert row["status"] == "approved"
    assert row["reviewed_by"] == "Amelia"
    assert row["edited_text"] == "Edited recap text"


def test_a_refused_review_is_a_message_not_an_error_page():
    report_id = _report("approved")
    response = client.post(
        f"/reports/{report_id}/review",
        content="action=approve&reviewer=Amelia",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "nothing%20to%20review" in response.headers["location"]


def test_generating_a_report_is_a_form_post_that_creates_a_run():
    response = client.post(
        "/reports/generate",
        content="client_id=tonys-pizza&client_name=Tony%27s&period=2026-07",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    run = db.query_one("SELECT * FROM runs WHERE workflow = 'monthly_report'")
    assert run is not None
    assert response.headers["location"].startswith(f"/runs/{run['id']}")


def test_the_dashboard_and_the_api_agree_about_a_report():
    report_id = _report("flagged")
    page = client.get("/reports").text
    api = client.get("/api/reports").json()

    assert "Tony&#39;s Pizza &amp; Grill" in page  # escaped, not executed
    assert api["reports"][0]["id"] == report_id
    assert api["reports"][0]["status"] == "flagged"
