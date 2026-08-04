"""The dashboard.

Rendering tests are usually low value — they assert that a template contains the
string it obviously contains. These don't: each one covers a property the
dashboard is *for*. Does it escape a hostile client name, does it show a skipped
step's reason rather than hiding it, does the retry button work without
JavaScript, and does the client-facing view leak operator internals.
"""

from __future__ import annotations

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
    assert f"0/{18 - skipped}" in page.text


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
    assert "Logo files" not in page                 # already received
    assert "Available dates for the shoot" in page  # optional, listed separately


@pytest.mark.parametrize("path", ["/", "/metrics", "/health"])
def test_the_shell_renders_with_no_data_at_all(path):
    """A clean clone opens the dashboard before sending anything to it."""
    assert client.get(path).status_code == 200
