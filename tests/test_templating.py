from __future__ import annotations

import pytest

from app.templating import (
    UndefinedInput,
    build_context,
    evaluate_condition,
    render_value,
    slugify,
)


@pytest.fixture
def context(payload):
    return build_context(payload, step_outputs={"monday_board": {"board_id": "brd_1"}})


def test_whole_expression_preserves_native_type(context):
    """`{{ owners_for(services) }}` must yield a list, not its repr."""
    result = render_value("{{ owners_for(services) }}", context)
    assert isinstance(result, list)
    assert "social@restaurantmediagroup.example" in result


def test_multiple_expressions_render_as_a_string(context):
    # The regression that broke the first end-to-end run: a greedy match
    # treated this as one expression and failed to compile it.
    assert render_value("{{ client_name }} — {{ location }}", context) == (
        "Tony's Pizza & Grill — Austin, TX"
    )


def test_step_output_reference(context):
    assert render_value("{{ steps.monday_board.output.board_id }}", context) == "brd_1"


def test_config_reference(context):
    assert render_value("{{ config.monday.client_template_id }}", context) == "10457821"


def test_nested_structures_render_recursively(context):
    rendered = render_value(
        {"name": "client-{{ client_name | slugify }}", "tags": ["{{ location }}", "static"]},
        context,
    )
    assert rendered == {
        "name": "client-tonys-pizza-grill",
        "tags": ["Austin, TX", "static"],
    }


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Tony's Pizza & Grill", "tonys-pizza-grill"),
        ("  Café  Nero  ", "cafe-nero"),
        ("Ohana — Hawai’i", "ohana-hawaii"),
    ],
)
def test_slugify(raw, expected):
    assert slugify(raw) == expected


def test_when_conditions(context):
    assert evaluate_condition("'social_media_management' in services", context) is True
    assert evaluate_condition("'google_ads' in services", context) is False
    assert evaluate_condition(None, context) is True


def test_unknown_variable_raises_rather_than_rendering_empty(context):
    """StrictUndefined: a typo in a workflow must fail loudly, not silently
    provision a client folder named 'None'."""
    with pytest.raises(UndefinedInput, match="nonexistent_field"):
        render_value("{{ nonexistent_field }}", context)


def test_document_checklist_is_service_scoped(context):
    kinds = {d["kind"] for d in render_value("{{ document_checklist_for(services) }}", context)}
    assert "meta_business_access" in kinds       # social was purchased
    assert "signed_agreement" in kinds           # always required
    assert "google_ads_access" not in kinds      # ads was not purchased
