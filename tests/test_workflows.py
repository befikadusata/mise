from __future__ import annotations

import pytest

from app.workflows import WorkflowError, _parse, load_all


def _definition(**overrides) -> dict:
    base = {
        "name": "t",
        "version": 1,
        "steps": [
            {"id": "a", "adapter": "drive", "action": "create_client_folder"},
            {"id": "b", "adapter": "monday", "action": "create_item", "depends_on": ["a"]},
        ],
    }
    base.update(overrides)
    return base


def test_valid_definition_parses():
    workflow = _parse(_definition(), "t.yaml")
    assert [s.id for s in workflow.steps] == ["a", "b"]


def test_unknown_dependency_rejected():
    definition = _definition(
        steps=[{"id": "a", "adapter": "drive", "action": "x", "depends_on": ["ghost"]}]
    )
    with pytest.raises(WorkflowError, match="unknown step 'ghost'"):
        _parse(definition, "t.yaml")


def test_cycle_rejected():
    """A cycle would deadlock the worker in total silence — no step ever becomes
    claimable and nothing errors. It has to be caught at load."""
    definition = _definition(
        steps=[
            {"id": "a", "adapter": "d", "action": "x", "depends_on": ["b"]},
            {"id": "b", "adapter": "d", "action": "x", "depends_on": ["a"]},
        ]
    )
    with pytest.raises(WorkflowError, match="cycle"):
        _parse(definition, "t.yaml")


def test_self_dependency_rejected():
    definition = _definition(
        steps=[{"id": "a", "adapter": "d", "action": "x", "depends_on": ["a"]}]
    )
    with pytest.raises(WorkflowError, match="depends on itself"):
        _parse(definition, "t.yaml")


def test_duplicate_step_id_rejected():
    definition = _definition(
        steps=[
            {"id": "a", "adapter": "d", "action": "x"},
            {"id": "a", "adapter": "d", "action": "y"},
        ]
    )
    with pytest.raises(WorkflowError, match="duplicate step id"):
        _parse(definition, "t.yaml")


def test_missing_key_rejected():
    with pytest.raises(WorkflowError, match="missing required key"):
        _parse({"name": "t", "version": 1}, "t.yaml")


def test_shipped_workflows_load_and_reference_real_adapters():
    from app.adapters import REGISTRY

    workflows = load_all()
    assert "client_onboarding" in workflows

    for workflow in workflows.values():
        for step in workflow.steps:
            assert step.adapter in REGISTRY, f"{step.id}: unknown adapter"
            assert step.action in REGISTRY[step.adapter], f"{step.id}: unknown action"
