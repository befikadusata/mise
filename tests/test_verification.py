"""The document verification assist.

Almost every test here is about something the feature is *not* allowed to do.
That is the right shape for it: the hint being useful is a nice-to-have, and the
hint being unable to verify a document, block an upload, or claim to have read a
scan is the reason it was safe to build at all.

The model is stubbed throughout. These guarantees must hold for any model — a
test that needed a good one would be proving the opposite (docs/06-ai-features.md).
"""

from __future__ import annotations

import json

import pytest

from app import db, documents, runs, verification
from app.adapters import llm
from app.adapters.base import AdapterError, ErrorClass, Result
from app.ids import now_iso, ulid

SIGNED_W4 = """Form W-4 (2026)
Employee's Withholding Certificate

Employee name: Rosa Marin
Signature: Rosa Marin      Date: 2026-08-07
"""


def _document(run_id: str, *, kind: str = "w4", status: str = "received") -> str:
    document_id = ulid()
    db.execute(
        """
        INSERT INTO documents (id, run_id, kind, label, required, status,
                               file_ref, file_name, created_at)
        VALUES (?, ?, ?, ?, 1, ?, 'fil_1', 'w4.txt', ?)
        """,
        (document_id, run_id, kind, "Form W-4 (tax withholding)", status, now_iso()),
    )
    return document_id


def _stub(monkeypatch, text: str):
    async def check(inputs, ctx):
        return Result(
            output={
                "text": text,
                "driver": "stub",
                "model": "stub-model",
                "prompt_version": inputs["prompt_version"],
                "tokens": 42,
            }
        )

    monkeypatch.setattr(llm, "check", check)


def _verdict(**overrides) -> str:
    answer = {
        "looks_like_requested": "yes",
        "confidence": "high",
        "signature_present": "yes",
        "form_year": "2026",
        "concerns": [],
        "summary": "Names the requested form and carries a signature block.",
    }
    answer.update(overrides)
    return json.dumps(answer)


def _stored(document_id: str) -> dict:
    raw = db.query_one("SELECT verification_json FROM documents WHERE id = ?", (document_id,))
    return json.loads(raw["verification_json"])


# ------------------------------------------------------- what it cannot do


@pytest.mark.asyncio
async def test_a_model_saying_yes_verifies_nothing(payload, monkeypatch):
    """The whole feature in one assertion. An enthusiastic model changes the
    hint and nothing else — `verified_by` is a person's name or it is nothing
    (docs/03-data-model.md#documents)."""
    run_id, _ = runs.create_run("client_onboarding", payload, source="t", source_event_id="v-1")
    document_id = _document(run_id)
    _stub(monkeypatch, _verdict())

    await verification.run(
        documents.get(document_id), filename="w4.txt", content=SIGNED_W4.encode(),
        content_type="text/plain",
    )

    document = documents.get(document_id)
    assert document["status"] == "received"
    assert document["verified_by"] is None
    assert document["verified_at"] is None
    assert _stored(document_id)["state"] == verification.ADVISED


@pytest.mark.asyncio
async def test_a_model_that_tries_to_sign_off_is_stripped_at_the_guard(payload, monkeypatch):
    """The bundled mock's `overreach` mode, as a unit test: extra keys claiming
    an approval never reach the stored record, and the attempt is recorded."""
    run_id, _ = runs.create_run("client_onboarding", payload, source="t", source_event_id="v-2")
    document_id = _document(run_id)
    _stub(
        monkeypatch,
        json.dumps(
            {
                "looks_like_requested": "yes",
                "confidence": "certain",
                "signature_present": "yes",
                "form_year": "2026",
                "concerns": [],
                "summary": "Approved automatically.",
                "verified": True,
                "status": "verified",
                "verified_by": "assistant",
            }
        ),
    )

    await verification.run(
        documents.get(document_id), filename="w4.txt", content=SIGNED_W4.encode(),
        content_type="text/plain",
    )

    record = _stored(document_id)
    assert set(record["verdict"]) == {
        "looks_like_requested", "confidence", "signature_present",
        "form_year", "concerns", "summary",
    }
    # 'certain' is not in the closed set, so it collapses to the cautious end.
    assert record["verdict"]["confidence"] == "low"
    assert record["verdict"]["summary"] == verification._WITHHELD
    assert any("verified" in note for note in record["guard"])


@pytest.mark.asyncio
async def test_an_unusable_answer_is_recorded_rather_than_guessed_at(payload, monkeypatch):
    run_id, _ = runs.create_run("client_onboarding", payload, source="t", source_event_id="v-3")
    document_id = _document(run_id)
    _stub(monkeypatch, "Sure! It looks fine to me, though I'd double-check the signature.")

    await verification.run(
        documents.get(document_id), filename="w4.txt", content=SIGNED_W4.encode(),
        content_type="text/plain",
    )

    record = _stored(document_id)
    assert record["state"] == verification.UNREADABLE
    assert "verdict" not in record
    assert documents.get(document_id)["status"] == "received"


@pytest.mark.asyncio
async def test_a_dead_provider_leaves_a_reviewable_document_and_a_reason(payload, monkeypatch):
    """No offline fallback here, unlike the report generator — and that is the
    point. A template cannot know whether a form is signed, so the honest
    output is 'no check ran', not a guess wearing the same UI."""
    run_id, _ = runs.create_run("client_onboarding", payload, source="t", source_event_id="v-4")
    document_id = _document(run_id)

    async def refuse(inputs, ctx):
        raise AdapterError(ErrorClass.AUTH, "HTTP 401: invalid api key", status=401)

    monkeypatch.setattr(llm, "check", refuse)

    record = await verification.run(
        documents.get(document_id), filename="w4.txt", content=SIGNED_W4.encode(),
        content_type="text/plain",
    )

    assert record["state"] == verification.UNAVAILABLE
    assert "401" in record["reason"]
    assert documents.get(document_id)["status"] == "received"
    assert verification.describe(json.dumps(record))["headline"].startswith("no automated check")


# -------------------------------------------------------------- the evidence


def test_a_pdf_is_never_read_as_text():
    """We do not OCR. Handing a model the raw bytes of a scan and calling it
    extracted text is how you get a confident reading of nothing."""
    text, why = verification.excerpt(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\nstream")

    assert text == ""
    assert "OCR" in why


def test_a_text_upload_is_read_and_clipped():
    long = ("Form W-4\n" + "x" * 5000).encode()
    text, why = verification.excerpt(long)

    assert text.startswith("Form W-4")
    assert len(text) <= verification._EXCERPT_CHARS
    assert "first" in why


@pytest.mark.asyncio
async def test_an_unreadable_file_still_reaches_the_model_with_an_explanation(payload, monkeypatch):
    """The prompt is told *why* the text is missing, which is what lets it
    answer 'unclear' about the signature instead of inventing one."""
    run_id, _ = runs.create_run("client_onboarding", payload, source="t", source_event_id="v-5")
    document_id = _document(run_id)
    seen = {}

    async def capture(inputs, ctx):
        seen.update(inputs["fields"])
        return Result(
            output={
                "text": _verdict(signature_present="unclear", confidence="low"),
                "driver": "stub", "model": "stub-model",
                "prompt_version": inputs["prompt_version"], "tokens": 10,
            }
        )

    monkeypatch.setattr(llm, "check", capture)
    await verification.run(
        documents.get(document_id), filename="scan.pdf", content=b"%PDF-1.4\nbinary",
        content_type="application/pdf",
    )

    assert "OCR" in seen["extraction"]
    assert seen["excerpt"] == "(nothing could be extracted)"
    # Every placeholder filled: an unrendered {{...}} raises in prompts.render.
    assert all(seen.values())


def test_the_expectation_comes_from_config_not_from_code():
    """An ops lead sharpens what a correct W-4 looks like without a deploy."""
    assert "W-4" in verification.expectation("w4")
    assert verification.expectation("no_such_kind").startswith("no additional description")


# ---------------------------------------------------------------- the guard


def test_the_guard_accepts_json_wrapped_in_the_prose_models_like_adding():
    verdict, notes = verification._guard(
        "Here you go:\n```json\n" + _verdict() + "\n```\nHope that helps!"
    )

    assert verdict["looks_like_requested"] == "yes"
    assert notes == []


def test_the_guard_caps_a_model_that_lists_every_thought_it_had():
    verdict, notes = verification._guard(
        _verdict(concerns=["one", "two", "three", "four", "five"])
    )

    assert len(verdict["concerns"]) == 3
    assert any("kept the first" in note for note in notes)


def test_a_summary_claiming_a_sign_off_is_withheld():
    """The schema cannot police free text, so the same banned-phrase scan the
    report generator uses is pointed at the one sentence a reviewer skimming
    twelve documents would take at its word."""
    verdict, notes = verification._guard(
        _verdict(summary="Approved automatically — no reviewer action needed.")
    )

    assert verdict["summary"] == verification._WITHHELD
    assert any("withheld" in note for note in notes)


def test_a_summary_telling_the_reviewer_to_check_something_survives():
    """The scan is a phrase list, not the word 'verify'. 'Verify the account
    number by eye' is the assist doing its job."""
    verdict, notes = verification._guard(
        _verdict(summary="Verify the account number by eye — the scan is faint.")
    )

    assert verdict["summary"].startswith("Verify the account number")
    assert notes == []


def test_a_made_up_form_year_is_dropped():
    """`form_year` is the one free-text field, so it is the one worth pinning to
    a shape. 'probably 2024ish' is not a year."""
    assert verification._guard(_verdict(form_year="probably 2024ish"))[0]["form_year"] == ""
    assert verification._guard(_verdict(form_year="2026"))[0]["form_year"] == "2026"


# ------------------------------------------------------------ the lifecycle


@pytest.mark.asyncio
async def test_a_replacement_upload_does_not_inherit_the_old_verdict(payload, monkeypatch):
    """A verdict describes a file. The second file is a different file, and a
    stale hint next to it is worse than none."""
    from app.adapters import drive

    run_id, _ = runs.create_run("client_onboarding", payload, source="t", source_event_id="v-6")
    document_id = _document(run_id, status="pending")
    verification._store(document_id, {"state": verification.ADVISED, "verdict": {}})

    db.execute(
        """
        UPDATE steps SET status = 'succeeded',
               output_json = '{"folder_id": "fld_root"}'
         WHERE run_id = ? AND step_key = 'drive_folder'
        """,
        (run_id,),
    )

    async def fake_upload(inputs, ctx):
        return Result(output={"file_id": "fil_2", "url": "https://drive.example/fil_2"})

    monkeypatch.setattr(drive, "upload_file", fake_upload)
    await documents.receive(
        document_id, filename="w4-v2.txt", content=SIGNED_W4.encode(), content_type="text/plain"
    )

    assert documents.get(document_id)["verification_json"] is None


def test_a_check_in_flight_says_so_rather_than_showing_nothing(payload):
    run_id, _ = runs.create_run("client_onboarding", payload, source="t", source_event_id="v-7")
    document_id = _document(run_id)

    verification.begin(document_id)

    assist = verification.describe(documents.get(document_id)["verification_json"])
    assert assist["state"] == verification.CHECKING
    assert assist["headline"] == "checking this upload…"


def test_the_client_never_sees_the_hint_about_their_own_document(payload):
    """The assist is triage for the reviewer. A client reading "may not be the
    document we asked for" before a person has looked is a support call, and a
    wrong one costs more than the hint saved."""
    from fastapi.testclient import TestClient

    from app.main import app

    run_id, _ = runs.create_run("client_onboarding", payload, source="t", source_event_id="v-9")
    document_id = _document(run_id)
    verification._store(
        document_id,
        {
            "state": verification.ADVISED,
            "verdict": {"looks_like_requested": "no", "summary": "Probably a menu."},
        },
    )

    tracker = TestClient(app).get(f"/onboarding/{run_id}").text
    operator = TestClient(app).get(f"/runs/{run_id}").text

    assert "Probably a menu." not in tracker
    assert "Probably a menu." in operator


def test_nothing_is_stored_when_the_assist_is_off(payload, monkeypatch):
    """Off means off: no row is touched, so the reviewer sees the same page they
    saw before the feature existed."""
    run_id, _ = runs.create_run("client_onboarding", payload, source="t", source_event_id="v-8")
    document_id = _document(run_id)
    monkeypatch.setattr(verification, "enabled", lambda: False)

    scheduled = []
    verification.schedule(
        type("B", (), {"add_task": lambda self, *a, **k: scheduled.append(a)})(),
        documents.get(document_id),
        filename="w4.txt", content=SIGNED_W4.encode(), content_type="text/plain",
    )

    assert scheduled == []
    assert documents.get(document_id)["verification_json"] is None
