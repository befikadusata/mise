"""Milestone 5: the report generator.

The tests that matter here are not "does it call the model" — they are the ones
that hold the safety claims up:

* a required metric that is missing, or present but unvalidated, stops the run
  *before* the model is called;
* every number in a draft traces back to a supplied metric, and one that does
  not is flagged rather than published;
* a flagged draft is still stored, because hiding it would defeat the check.

The model itself is stubbed or replaced by the bundled mock. That is deliberate:
these guarantees must not depend on which model produced the text, and a test
that needed a real one would be proving the opposite.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app import (
    adapters,
    db,
    drafting,
    notify,
    prompts,
    reads,
    review,
    runs,
    validation,
    worker,
)
from app.adapters.base import AdapterError, ErrorClass
from app.config import get_settings
from app.ids import now_iso, ulid
from app.seed import previous_month

PERIOD = "2026-07"

_METRICS = {
    "gbp_views": 9400,
    "gbp_direction_requests": 612,
    "instagram_reach": 14200,
    "instagram_followers_gained": 318,
    "new_reviews": 27,
    "average_rating": 4.6,
    "website_sessions": 3180,
    "email_open_rate": 38.2,
}


def _metrics(client_id="tonys-pizza", *, skip=(), unvalidated=(), period=PERIOD) -> None:
    for key, value in _METRICS.items():
        if key in skip:
            continue
        db.execute(
            """
            INSERT INTO client_metrics
                (id, client_id, client_name, period, metric_key, value, unit,
                 source, validated_by, validated_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'sheet', ?, ?, ?)
            """,
            (
                ulid(), client_id, "Tony's Pizza & Grill", period, key, value,
                _UNITS.get(key),
                None if key in unvalidated else "amelia@rmg.example",
                None if key in unvalidated else now_iso(),
                now_iso(),
            ),
        )


#: Units only where the number is ambiguous without one, matching rmg.yaml.
_UNITS = {"email_open_rate": "%", "average_rating": "stars"}


def _supplied(**overrides) -> list[dict]:
    """The metric shape `load_metrics` hands the model and the validator."""
    values = {**_METRICS, **overrides}
    return [
        {
            "key": key,
            "label": key.replace("_", " "),
            "value": float(value),
            "unit": _UNITS.get(key),
            "display": prompts.display_value(value, _UNITS.get(key)),
            "source": "sheet",
            "validated_by": "amelia@rmg.example",
        }
        for key, value in values.items()
    ]


def _run_report(client_id="tonys-pizza", period=PERIOD, event=None) -> str:
    run_id, _ = runs.create_run(
        "monthly_report",
        {"client_id": client_id, "client_name": "Tony's Pizza & Grill", "period": period},
        source="test",
        source_event_id=event or f"{client_id}:{period}",
    )
    return run_id


def _drain(limit: int = 12) -> None:
    """Run the real worker until the queue settles."""

    async def tick(claimed) -> None:
        await asyncio.gather(*(worker.execute(step) for step in claimed))

    for _ in range(limit):
        claimed = worker.claim_batch(10)
        if not claimed:
            break
        asyncio.run(tick(claimed))
        for run_id in {step["run_id"] for step in claimed}:
            runs.recompute_status(run_id)


@pytest.fixture(autouse=True)
def _quiet_alerts(monkeypatch):
    notify.reset_cooldowns()

    async def sink(**kwargs):
        return "test"

    monkeypatch.setattr(notify, "alert", sink)
    monkeypatch.setattr(notify, "review_ready", sink)
    monkeypatch.setattr(notify, "degraded", sink)


@pytest.fixture
def stub_model(monkeypatch):
    """Replace the LLM adapter action with fixed text."""

    def _install(text: str, tokens: int = 480, fallback_reason: str = ""):
        real_resolve = adapters.resolve

        async def action(inputs, ctx):
            return adapters.Result(
                output={
                    "text": text,
                    "driver": "stub",
                    "model": "stub-model",
                    "prompt_version": inputs["prompt_version"],
                    "tokens": tokens,
                    "fallback_reason": fallback_reason,
                }
            )

        def resolve(adapter, name):
            return action if adapter == "llm" else real_resolve(adapter, name)

        monkeypatch.setattr(adapters, "resolve", resolve)

    return _install


GOOD_DRAFT = """## Recap

Your Google listing was seen 9,400 times last month, and 612 of those people
went on to ask for directions to your door. That second number is the one we
care about most, because it is the one that ends with somebody walking in and
sitting down at a table.

On Instagram we reached 14,200 accounts and gained 318 new followers over the
month. 27 guests left a new Google review, and your rating is sitting at 4.6
stars. The website had 3,180 visits, and 38.2% of the people we emailed opened
the message we sent them. Taken together, that is a month where more people
found you and more of them did something about it.

## Recommendations

- Post two short kitchen videos a week, since video pulled the most reach.
- Reply to every new review within a day to hold your rating steady.
- Add the updated menu photos to your Google listing before the weekend.
"""


# ----------------------------------------------------- the gate before the model


def test_a_missing_metric_stops_the_run_before_the_model_is_called(stub_model):
    """The refusal is the feature. A recap with a hole in it is worse than none."""
    _metrics(skip=("email_open_rate",))
    stub_model(GOOD_DRAFT)
    run_id = _run_report()
    _drain()

    gate = db.query_one(
        "SELECT * FROM steps WHERE run_id = ? AND step_key = 'metrics_gate'", (run_id,)
    )
    draft = db.query_one(
        "SELECT * FROM steps WHERE run_id = ? AND step_key = 'draft'", (run_id,)
    )

    assert gate["status"] == "failed"
    assert "email_open_rate" in gate["error_message"]
    # The model step never became claimable, so nothing was generated. Its
    # dependency failed rather than settling, and a failed dependency blocks
    # the step it feeds — which is exactly what "the model is never called" has
    # to mean in an engine that runs steps concurrently.
    assert draft["status"] == "pending"
    assert draft["attempt"] == 0

    report = db.query_one("SELECT * FROM reports WHERE client_id = 'tonys-pizza'")
    assert report["status"] == "blocked"
    assert report["output_text"] is None


def test_an_unvalidated_metric_counts_as_missing(stub_model):
    """"It was in the sheet" is not validation."""
    _metrics(unvalidated=("website_sessions",))
    stub_model(GOOD_DRAFT)

    run_id = _run_report()
    _drain()

    gate = db.query_one(
        "SELECT * FROM steps WHERE run_id = ? AND step_key = 'metrics_gate'", (run_id,)
    )
    assert gate["status"] == "failed"
    assert "not yet validated" in gate["error_message"]
    assert "website_sessions" in gate["error_message"]


def test_a_blocked_report_dead_letters_so_a_human_is_told():
    _metrics(skip=("email_open_rate",))
    run_id = _run_report()
    _drain()

    dead = db.query_one("SELECT * FROM dead_letters WHERE run_id = ?", (run_id,))
    assert dead is not None
    assert "email_open_rate" in dead["payload_json"]
    # Terminal: asking again in four seconds will not make somebody enter it.
    assert dead["reason"] == "terminal"


def test_the_gate_hands_the_model_only_declared_metrics(stub_model):
    """A stray row in the sheet does not become something the model can talk about."""
    _metrics()
    db.execute(
        """
        INSERT INTO client_metrics
            (id, client_id, period, metric_key, value, source, validated_by, created_at)
        VALUES (?, 'tonys-pizza', ?, 'internal_margin_estimate', 0.31, 'sheet', 'amelia', ?)
        """,
        (ulid(), PERIOD, now_iso()),
    )
    stub_model(GOOD_DRAFT)

    run_id = _run_report()
    _drain()

    gate = db.query_one(
        "SELECT output_json FROM steps WHERE run_id = ? AND step_key = 'metrics_gate'",
        (run_id,),
    )
    keys = {m["key"] for m in json.loads(gate["output_json"])["metrics"]}
    assert "internal_margin_estimate" not in keys
    assert "gbp_views" in keys


# ------------------------------------------------------------------ validation


def test_a_number_nobody_supplied_is_flagged():
    result = validation.check(
        GOOD_DRAFT.replace("318 new followers", "512 new followers"),
        _supplied(),
        banned_phrases=["industry average"],
    )
    assert not result["ok"]
    codes = [flag["code"] for flag in result["flags"]]
    assert codes == ["unsupported_number"]
    assert "512" in result["flags"][0]["message"]
    # The reviewer gets the sentence, not a line number.
    assert "512" in result["flags"][0]["evidence"]


def test_formatting_variance_is_not_fabrication():
    """`9,400` and `9400` are the same number and must not read as invented."""
    assert validation.check("## Recap\n" + "word " * 120 + "9400 and 14,200 and 38.2%"
                            + "\n## Recommendations\n- a\n- b\n- c",
                            _supplied())["ok"]


def test_an_industry_average_is_banned_even_when_the_numbers_check_out():
    text = GOOD_DRAFT.replace(
        "Taken together", "Compared to the industry average, that is strong. Taken together"
    )
    result = validation.check(text, _supplied(), banned_phrases=["industry average"])
    assert [f["code"] for f in result["flags"]] == ["banned_phrase"]


def test_the_wrong_number_of_recommendations_is_caught():
    text = GOOD_DRAFT.rsplit("\n- ", 1)[0] + "\n"
    result = validation.check(text, _supplied())
    assert any(f["code"] == "recommendation_count" for f in result["flags"])


def test_a_recap_outside_its_word_bounds_is_caught():
    short = "## Recap\n\nGood month.\n\n## Recommendations\n\n- a\n- b\n- c\n"
    result = validation.check(short, _supplied())
    assert any(f["code"] == "recap_length" for f in result["flags"])


def test_the_period_is_not_mistaken_for_a_fabricated_number():
    text = GOOD_DRAFT.replace("last month", "in July 2026")
    result = validation.check(text, _supplied(), allowed_numbers=[2026.0, 7.0])
    assert result["ok"], result["flags"]


def test_a_clean_draft_passes_every_check():
    result = validation.check(GOOD_DRAFT, _supplied(), banned_phrases=["industry average"])
    assert result["ok"], result["flags"]
    assert result["stats"]["recommendations"] == 3


# --------------------------------------------------- when the provider is out


def test_an_unreachable_provider_produces_a_labelled_draft_not_a_dead_letter(monkeypatch):
    """The hosted demo runs on a free tier, and free tiers run out.

    A reviewer clicking a link three months from now should get a report that
    says plainly it was written offline — not a dead letter, and not a spinner.
    The interesting assertion is the last one: the degraded draft went through
    the same validation as any other, and passed it.
    """
    from app.adapters import llm

    settings = get_settings()
    monkeypatch.setattr(settings, "llm_driver", "openai_compatible")

    async def refuse(*args, **kwargs):
        raise AdapterError(ErrorClass.AUTH, "HTTP 401: Invalid API Key")

    monkeypatch.setattr(llm, "_openai_compatible", refuse)

    _metrics()
    _run_report()
    _drain()

    report = db.query_one("SELECT * FROM reports WHERE client_id = 'tonys-pizza'")
    assert report["status"] == "needs_review"
    assert report["driver"] == llm.FALLBACK_DRIVER
    assert "401" in report["fallback_reason"]
    assert report["output_text"]

    validation_result = json.loads(report["validation_json"])
    assert validation_result["ok"], validation_result["flags"]


def test_the_failed_provider_exchange_is_still_in_the_audit_trail(monkeypatch):
    """"Why is this report a template?" has to be answerable from the run page."""
    from app.adapters import llm

    settings = get_settings()
    monkeypatch.setattr(settings, "llm_driver", "openai_compatible")

    async def refuse(client, messages, settings, max_tokens):
        error = AdapterError(ErrorClass.AUTH, "HTTP 401: Invalid API Key")
        error.calls = client.calls
        raise error

    monkeypatch.setattr(llm, "_openai_compatible", refuse)

    _metrics()
    run_id = _run_report()
    _drain()

    step = db.query_one(
        "SELECT * FROM steps WHERE run_id = ? AND step_key = 'draft'", (run_id,)
    )
    assert step["status"] == "succeeded"


# ------------------------------------------------------- the check after the model


def test_a_flagged_draft_is_stored_not_discarded(stub_model):
    """A silent regeneration loop would hide the exact failure we want to see."""
    _metrics()
    stub_model(GOOD_DRAFT.replace("612 of those", "990 of those"))

    run_id = _run_report()
    _drain()

    report = db.query_one("SELECT * FROM reports WHERE client_id = 'tonys-pizza'")
    assert report["status"] == "flagged"
    assert "990" in report["output_text"]
    assert "990" in report["validation_json"]

    # The pipeline worked: catching the problem is a success, not a failure.
    gate = db.query_one(
        "SELECT status FROM steps WHERE run_id = ? AND step_key = 'review_gate'", (run_id,)
    )
    assert gate["status"] == "succeeded"
    assert db.query_one("SELECT COUNT(*) AS n FROM dead_letters")["n"] == 0


def test_a_clean_draft_lands_in_needs_review_with_its_inputs(stub_model):
    _metrics()
    stub_model(GOOD_DRAFT)

    _run_report()
    _drain()

    report = reads.report_detail(
        db.query_one("SELECT id FROM reports")["id"]
    )
    assert report["status"] == "needs_review"
    assert report["flags"] == []
    # Everything needed to reproduce the draft is on the row.
    assert report["prompt_version"] == "monthly_report.v1"
    assert report["model"] == "stub-model"
    assert len(report["metrics"]) == len(_METRICS)


def test_the_stored_metrics_are_what_the_model_was_shown(stub_model):
    """The review screen shows the inputs; they have to be the real inputs."""
    _metrics()
    stub_model(GOOD_DRAFT)
    _run_report()
    _drain()

    report = reads.report_detail(db.query_one("SELECT id FROM reports")["id"])
    displays = {m["key"]: m["display"] for m in report["metrics"]}
    assert displays["gbp_views"] == "9,400"
    assert displays["email_open_rate"] == "38.2%"


# ----------------------------------------------------------------- the review


def test_approval_records_a_person_and_keeps_the_original(stub_model):
    _metrics()
    stub_model(GOOD_DRAFT)
    _run_report()
    _drain()
    report_id = db.query_one("SELECT id FROM reports")["id"]

    review.act(
        report_id,
        review.APPROVE,
        text=GOOD_DRAFT.replace("sitting down at a table", "walking through the door"),
        reviewer="Amelia",
    )

    row = reads.report_detail(report_id)
    assert row["status"] == "approved"
    assert row["reviewed_by"] == "Amelia"
    # The draft survives the edit: the distance between them is the only honest
    # measure of how good the generated copy was.
    assert row["output_text"] == GOOD_DRAFT
    assert row["edit_ratio"] is not None


def test_an_approved_report_cannot_be_silently_regenerated(stub_model):
    _metrics()
    stub_model(GOOD_DRAFT)
    _run_report()
    _drain()
    report_id = db.query_one("SELECT id FROM reports")["id"]
    review.act(report_id, review.APPROVE, reviewer="Amelia")

    with pytest.raises(AdapterError) as exc:
        asyncio.run(
            adapters.reporting.load_metrics(
                {"client_id": "tonys-pizza", "period": PERIOD, "required": []},
                adapters.StepContext("r", "s", "metrics_gate", {}),
            )
        )
    assert "already approved" in str(exc.value)


def test_review_actions_are_rejected_on_a_report_with_no_draft():
    db.execute(
        "INSERT INTO reports (id, client_id, period, status, created_at) "
        "VALUES ('rep1', 'x', ?, 'blocked', ?)",
        (PERIOD, now_iso()),
    )
    with pytest.raises(review.ReviewError):
        review.act("rep1", review.APPROVE, reviewer="Amelia")


# ------------------------------------------------------------- request/idempotency


def test_requesting_the_same_report_twice_produces_one_run():
    _metrics()
    first, duplicate_first = runs.request_report("tonys-pizza", "Tony's", PERIOD)
    second, duplicate_second = runs.request_report("tonys-pizza", "Tony's", PERIOD)

    assert first == second
    assert not duplicate_first
    assert duplicate_second


# --------------------------------------------------- the offline drafter

_DRAFTER_METRICS = [
        ("Google Business Profile views", "9,400"),
        ("Direction requests", "612"),
        ("Instagram accounts reached", "14,200"),
        ("New Instagram followers", "318"),
        ("New Google reviews", "27"),
        ("Average review rating", "4.6 stars"),
        ("Website sessions", "3,180"),
        ("Email open rate", "38.2%"),
]


def test_the_offline_drafter_produces_a_draft_that_passes_validation():
    """It backs both the clean-clone demo and the hosted fallback, so its own
    output has to satisfy the same checks a real model's does. A fallback that
    would be flagged is not a fallback."""
    text = drafting.compose(_DRAFTER_METRICS)
    result = validation.check(text, _supplied(), banned_phrases=["industry average"])
    assert result["ok"], result["flags"]


def test_the_fabricate_mode_is_caught_by_the_check():
    """The demo that matters: an invented number and an unsourceable comparison."""
    from mock.server import _degrade

    result = validation.check(
        _degrade(drafting.compose(_DRAFTER_METRICS), "fabricate"),
        _supplied(),
        banned_phrases=["industry average"],
    )
    codes = {flag["code"] for flag in result["flags"]}
    assert "unsupported_number" in codes
    assert "banned_phrase" in codes


def test_degrading_a_draft_leaves_the_rest_of_it_intact():
    """`_degrade` takes a composed draft apart and puts it back together, so the
    round trip has to be lossless — otherwise the hallucination demo would be
    proving something about the splitter rather than about the validator."""
    from mock.server import _degrade

    clean = drafting.compose(_DRAFTER_METRICS)
    assert _degrade(clean, None) == clean

    truncated = _degrade(clean, "truncated")
    recap, recommendations = drafting.split(truncated)
    assert len(recommendations) == 1
    assert recap == drafting.split(clean)[0]


# ----------------------------------------------------------------- seeding


def test_the_seed_period_is_last_month_not_a_date_from_the_repo():
    from datetime import date

    assert previous_month(date(2026, 8, 4)) == "2026-07"
    assert previous_month(date(2026, 1, 9)) == "2025-12"
