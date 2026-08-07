"""The form intake bridge.

The claims worth testing here are the ones a happy-path test would miss: that a
prose option label becomes the slug a `when:` tests, that an option with no
mapping is rejected by name rather than dropped, and that a form vendor's
signature is checked with the vendor's own scheme.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import db, forms
from app.config import get_settings
from app.main import app

SECRET = "typeform-test-secret"


@pytest.fixture(autouse=True)
def typeform_secret(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "typeform_secret", SECRET)
    return SECRET


# No `with`, so the lifespan never runs and neither does the worker: these tests
# inspect the plan a submission produces, and a worker executing it underneath
# them would be racing the assertions.
client = TestClient(app)


def typeform_body(services: list[str], event_id: str = "tf-1") -> bytes:
    return json.dumps(
        {
            "event_id": event_id,
            "event_type": "form_response",
            "form_response": {
                "form_id": "Kx7QpL2m",
                "token": event_id,
                "answers": [
                    {
                        "field": {"id": "nR4vTz", "ref": "client_name", "type": "short_text"},
                        "type": "text",
                        "text": "Tony's Pizza & Grill",
                    },
                    {
                        "field": {"id": "bK9wQe", "ref": "location", "type": "short_text"},
                        "type": "text",
                        "text": "Austin, TX",
                    },
                    {
                        "field": {"id": "mF2xCv", "ref": "primary_contact_email", "type": "email"},
                        "type": "email",
                        "email": "tony@tonyspizza.example",
                    },
                    {
                        "field": {"id": "pL8jHn", "ref": "services", "type": "multiple_choice"},
                        "type": "choices",
                        "choices": {"labels": services},
                    },
                ],
            },
        }
    ).encode()


def typeform_headers(body: bytes, secret: str = SECRET) -> dict:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).digest()
    return {
        "Content-Type": "application/json",
        "Typeform-Signature": f"sha256={base64.b64encode(digest).decode()}",
    }


def mise_headers(body: bytes, secret: str = "test-secret") -> dict:
    timestamp = str(int(time.time()))
    signature = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-Mise-Signature": f"sha256={signature}",
        "X-Mise-Timestamp": timestamp,
    }


# --- mapping ---------------------------------------------------------------


def test_prose_labels_become_the_slugs_a_condition_tests():
    payload = forms.to_inputs(
        "client_onboarding",
        {
            "client_name": "Tony's Pizza & Grill",
            "location": "Austin, TX",
            "primary_contact_email": "tony@tonyspizza.example",
            "services": ["Social Media Management", "Food Photography"],
        },
    )
    assert payload["services"] == ["social_media_management", "food_photography"]


def test_already_canonical_options_pass_through():
    """A form whose option *values* were set to the slug needs no translation."""
    payload = forms.to_inputs("client_onboarding", {"services": ["google_ads"]})
    assert payload["services"] == ["google_ads"]


def test_google_forms_question_titles_map_to_the_same_inputs():
    """One mapping, two providers — aliases are what make that work."""
    payload = forms.to_inputs(
        "client_onboarding",
        {
            "Restaurant name": "Tony's Pizza & Grill",
            "City and state": "Austin, TX",
            "Best email for your main contact": "tony@tonyspizza.example",
            "Which services are you signing up for?": ["Google Ads"],
        },
    )
    assert payload == {
        "client_name": "Tony's Pizza & Grill",
        "location": "Austin, TX",
        "primary_contact_email": "tony@tonyspizza.example",
        "services": ["google_ads"],
    }


def test_an_unmapped_option_is_rejected_by_name_not_dropped():
    """The whole point. A dropped service is a client silently half-onboarded."""
    with pytest.raises(forms.FormError, match="Drone Videography"):
        forms.to_inputs(
            "client_onboarding", {"services": ["Google Ads", "Drone Videography"]}
        )


def test_empty_answers_do_not_become_empty_inputs():
    """Absent beats blank: `create_run` can report a missing input, a workflow
    cannot un-render an empty board name."""
    payload = forms.to_inputs("client_onboarding", {"client_name": "", "location": "Austin, TX"})
    assert "client_name" not in payload


def test_a_workflow_with_no_mapping_is_refused():
    with pytest.raises(forms.FormError, match="no form mapping"):
        forms.to_inputs("monthly_report", {"client_id": "x"})


def test_mappings_are_valid_against_their_workflows():
    """What runs at boot: every required input has a form field behind it."""
    covered = forms.validate_mappings()
    assert covered["client_onboarding"] >= 4
    assert covered["employee_onboarding"] >= 7


# --- payload shapes --------------------------------------------------------


def test_typeform_answers_flatten_by_answer_type():
    body = json.loads(typeform_body(["Google Ads"]))
    answers, event_id = forms._typeform_answers(body)
    assert answers["client_name"] == "Tony's Pizza & Grill"
    assert answers["primary_contact_email"] == "tony@tonyspizza.example"
    assert answers["services"] == ["Google Ads"]
    assert event_id == "tf-1"


def test_typeform_hidden_fields_are_answers_too():
    body = {"form_response": {"token": "t", "hidden": {"location": "Austin, TX"}, "answers": []}}
    answers, _ = forms._typeform_answers(body)
    assert answers["location"] == "Austin, TX"


def test_typeform_other_option_is_carried_through_to_be_rejected():
    """Free text a respondent typed is a service nobody configured."""
    body = {
        "form_response": {
            "token": "t",
            "answers": [
                {
                    "field": {"ref": "services"},
                    "type": "choices",
                    "choices": {"labels": ["Google Ads"], "other": "Drone Videography"},
                }
            ],
        }
    }
    answers, _ = forms._typeform_answers(body)
    assert answers["services"] == ["Google Ads", "Drone Videography"]


def test_a_non_typeform_body_is_a_form_error():
    with pytest.raises(forms.FormError, match="form_response"):
        forms._typeform_answers({"hello": "world"})


# --- route -----------------------------------------------------------------


def test_a_signed_typeform_submission_starts_a_run():
    body = typeform_body(["Social Media Management", "Food Photography"])
    response = client.post(
        "/forms/typeform/client_onboarding", content=body, headers=typeform_headers(body)
    )
    assert response.status_code == 202

    run_id = response.json()["run_id"]
    run = db.query_one("SELECT * FROM runs WHERE id = ?", (run_id,))
    assert run["subject_ref"] == "Tony's Pizza & Grill"

    # The translation reached the plan: two service tasks run, the rest skip.
    stored = json.loads(run["payload_json"])
    assert stored["services"] == ["social_media_management", "food_photography"]
    running = db.query(
        "SELECT step_key FROM steps WHERE run_id = ? AND status = 'pending' "
        "AND step_key LIKE 'task_%'",
        (run_id,),
    )
    assert {row["step_key"] for row in running} == {"task_social", "task_photography"}


def test_redelivery_of_the_same_submission_is_a_no_op():
    body = typeform_body(["Google Ads"], event_id="tf-redelivered")
    headers = typeform_headers(body)
    first = client.post("/forms/typeform/client_onboarding", content=body, headers=headers)
    second = client.post("/forms/typeform/client_onboarding", content=body, headers=headers)

    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json() == {"run_id": first.json()["run_id"], "status": "duplicate"}
    assert db.query_one("SELECT COUNT(*) AS n FROM runs")["n"] == 1


def test_a_bad_typeform_signature_never_reaches_the_parser():
    body = typeform_body(["Google Ads"])
    headers = typeform_headers(body, secret="not-the-secret")
    response = client.post("/forms/typeform/client_onboarding", content=body, headers=headers)
    assert response.status_code == 401
    assert db.query_one("SELECT COUNT(*) AS n FROM runs")["n"] == 0


def test_a_hex_signature_is_not_accepted_where_base64_is_required():
    """Typeform's scheme is base64. Accepting hex too would mean the comparison
    is looser than the vendor's."""
    body = typeform_body(["Google Ads"])
    hexed = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    response = client.post(
        "/forms/typeform/client_onboarding",
        content=body,
        headers={"Content-Type": "application/json", "Typeform-Signature": f"sha256={hexed}"},
    )
    assert response.status_code == 401


def test_a_missing_signature_is_rejected():
    body = typeform_body(["Google Ads"])
    response = client.post(
        "/forms/typeform/client_onboarding",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 401


def test_an_unmapped_option_is_a_400_naming_it():
    body = typeform_body(["Google Ads", "Drone Videography"])
    response = client.post(
        "/forms/typeform/client_onboarding", content=body, headers=typeform_headers(body)
    )
    assert response.status_code == 400
    assert "Drone Videography" in response.json()["detail"]
    assert db.query_one("SELECT COUNT(*) AS n FROM runs")["n"] == 0


def test_a_submission_missing_a_required_input_is_a_400():
    body = json.dumps(
        {
            "event_id": "tf-partial",
            "form_response": {
                "token": "tf-partial",
                "answers": [
                    {
                        "field": {"ref": "client_name"},
                        "type": "text",
                        "text": "Tony's Pizza & Grill",
                    }
                ],
            },
        }
    ).encode()
    response = client.post(
        "/forms/typeform/client_onboarding", content=body, headers=typeform_headers(body)
    )
    assert response.status_code == 400
    assert "missing required input" in response.json()["detail"]


def test_google_forms_uses_mises_own_signature():
    body = json.dumps(
        {
            "event_id": "gf-1",
            "answers": {
                "Restaurant name": "Tony's Pizza & Grill",
                "City and state": "Austin, TX",
                "Best email for your main contact": "tony@tonyspizza.example",
                "Which services are you signing up for?": ["Google Ads"],
            },
        }
    ).encode()
    response = client.post(
        "/forms/google_forms/client_onboarding", content=body, headers=mise_headers(body)
    )
    assert response.status_code == 202

    run = db.query_one("SELECT * FROM runs WHERE id = ?", (response.json()["run_id"],))
    assert json.loads(run["payload_json"])["services"] == ["google_ads"]


def test_the_same_submission_to_two_providers_is_two_runs():
    """Provider is part of the dedupe key. Two vendors reusing an ID is not a
    duplicate — it is a collision, and collapsing them would lose a client."""
    tf_body = typeform_body(["Google Ads"], event_id="shared-id")
    gf_body = json.dumps(
        {
            "event_id": "shared-id",
            "answers": {
                "Restaurant name": "Casa Verde Cantina",
                "City and state": "Denver, CO",
                "Best email for your main contact": "hola@casaverde.example",
                "Which services are you signing up for?": ["Google Ads"],
            },
        }
    ).encode()

    first = client.post(
        "/forms/typeform/client_onboarding", content=tf_body, headers=typeform_headers(tf_body)
    )
    second = client.post(
        "/forms/google_forms/client_onboarding", content=gf_body, headers=mise_headers(gf_body)
    )

    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["run_id"] != second.json()["run_id"]


def test_an_unknown_provider_is_a_404():
    response = client.post("/forms/jotform/client_onboarding", content=b"{}")
    assert response.status_code == 404


def test_typeform_intake_refuses_to_run_without_its_secret(monkeypatch):
    """A reachable route with no secret would accept anything that found it."""
    monkeypatch.setattr(get_settings(), "typeform_secret", "")
    body = typeform_body(["Google Ads"])
    response = client.post(
        "/forms/typeform/client_onboarding", content=body, headers=typeform_headers(body)
    )
    assert response.status_code == 503
