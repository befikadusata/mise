"""Workflow definitions: load, validate, materialise.

A workflow is data (docs/adr/0001-workflows-as-data.md). This module is the
interpretation layer that trade buys — and the price of the trade is paid here,
in validation, so that a malformed YAML file fails at load with a useful message
rather than halfway through provisioning a client.
"""

from __future__ import annotations

import functools
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .config import get_settings


class WorkflowError(Exception):
    """A workflow definition is malformed. Raised at load, never at runtime."""


@dataclass(frozen=True)
class Step:
    id: str
    adapter: str
    action: str
    # What this step means to a person. `task_gbp` is the right name in YAML and
    # the wrong thing to show a restaurant owner watching their onboarding, so
    # the plain-language version is declared next to the step rather than
    # reverse-engineered from the id in a template.
    label: str | None = None
    inputs: dict = field(default_factory=dict)
    depends_on: list[str] = field(default_factory=list)
    when: str | None = None
    max_attempts: int | None = None
    # Don't run this step until N days after intake. A document reminder is a
    # step like any other — it retries, dead-letters, alerts and replays — and
    # the only thing it needs that a provisioning step doesn't is a start time
    # (docs/adr/0009-documents-and-scheduled-steps.md).
    #
    # Fractional values are allowed and the unit is scaled by
    # SCHEDULE_DAY_SECONDS, which is what makes a nine-day chase sequence
    # demonstrable in nine seconds.
    after_days: float | None = None
    # Display-only, like `label`. A reminder is real work and belongs in the
    # operator's timeline; showing a client "3 of 12 complete" because we have
    # not yet nagged them twice is nonsense.
    internal: bool = False


@dataclass(frozen=True)
class Workflow:
    name: str
    version: int
    required_inputs: list[str]
    steps: list[Step]

    def step(self, step_id: str) -> Step:
        return next(s for s in self.steps if s.id == step_id)


def _parse(raw: dict, source: str) -> Workflow:
    for key in ("name", "version", "steps"):
        if key not in raw:
            raise WorkflowError(f"{source}: missing required key '{key}'")

    steps: list[Step] = []
    seen: set[str] = set()

    for index, block in enumerate(raw["steps"]):
        for key in ("id", "adapter", "action"):
            if key not in block:
                raise WorkflowError(f"{source}: step {index} is missing '{key}'")

        step_id = block["id"]
        if step_id in seen:
            raise WorkflowError(f"{source}: duplicate step id '{step_id}'")
        seen.add(step_id)

        steps.append(
            Step(
                id=step_id,
                adapter=block["adapter"],
                action=block["action"],
                label=block.get("label"),
                inputs=block.get("inputs", {}) or {},
                depends_on=block.get("depends_on", []) or [],
                when=block.get("when"),
                max_attempts=block.get("max_attempts"),
                after_days=_after_days(block, step_id, source),
                internal=bool(block.get("internal", False)),
            )
        )

    _validate_dag(steps, source)

    return Workflow(
        name=raw["name"],
        version=int(raw["version"]),
        required_inputs=(raw.get("inputs") or {}).get("required", []),
        steps=steps,
    )


def _after_days(block: dict, step_id: str, source: str) -> float | None:
    """Validate `after_days:` at load, because the alternative is silence.

    A string here would sail through as a non-numeric value and only surface
    when the intake tried to add it to a timestamp — at which point the run has
    already been created and the reminder is simply never scheduled.
    """
    raw = block.get("after_days")
    if raw is None:
        return None
    try:
        days = float(raw)
    except (TypeError, ValueError):
        raise WorkflowError(
            f"{source}: step '{step_id}' has a non-numeric after_days ({raw!r})"
        ) from None
    if days < 0:
        raise WorkflowError(f"{source}: step '{step_id}' has a negative after_days")
    return days


def _validate_dag(steps: list[Step], source: str) -> None:
    """Reject unknown and cyclic dependencies at load time.

    A cycle would deadlock the worker silently — no step ever becomes claimable
    and nothing errors. That is the worst class of bug to ship, so it is checked
    here where it costs one topological sort.
    """
    ids = {s.id for s in steps}
    for step in steps:
        for dep in step.depends_on:
            if dep not in ids:
                raise WorkflowError(
                    f"{source}: step '{step.id}' depends on unknown step '{dep}'"
                )
            if dep == step.id:
                raise WorkflowError(f"{source}: step '{step.id}' depends on itself")

    pending = {s.id: set(s.depends_on) for s in steps}
    resolved: set[str] = set()
    while pending:
        ready = [sid for sid, deps in pending.items() if deps <= resolved]
        if not ready:
            raise WorkflowError(
                f"{source}: dependency cycle among {sorted(pending)}"
            )
        for sid in ready:
            resolved.add(sid)
            del pending[sid]


@functools.lru_cache
def load_all() -> dict[str, Workflow]:
    directory = Path(get_settings().workflows_dir)
    workflows: dict[str, Workflow] = {}
    for path in sorted(directory.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text())
        workflow = _parse(raw, path.name)
        workflows[workflow.name] = workflow
    return workflows


def get(name: str) -> Workflow:
    workflows = load_all()
    if name not in workflows:
        raise WorkflowError(
            f"unknown workflow '{name}' (have: {', '.join(sorted(workflows))})"
        )
    return workflows[name]
