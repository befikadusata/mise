"""Rendering of workflow inputs and `when:` conditions.

Workflow YAML contains three kinds of expression:

    "{{ client_name }}"                        -> a string
    "{{ steps.monday_board.output.board_id }}" -> a value of whatever type it is
    "'google_ads' in services"                 -> a boolean (when:)

A whole-string expression returns its *native* Python value, so
`{{ owners_for(services) }}` yields a list rather than the string "['a', 'b']".
Anything with surrounding text renders as a string, as you would expect.

The environment is sandboxed. Workflow files are trusted repo content, but the
sandbox costs nothing and means a workflow file can never be an escape hatch
into the host — which matters the moment a non-engineer is editing them, which
is the entire point of ADR-0001.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from jinja2 import StrictUndefined, Undefined
from jinja2.sandbox import SandboxedEnvironment

from .config import get_agency_config

# A *single* expression spanning the whole string. The inner group must not
# contain a closing delimiter, or "{{ a }} — {{ b }}" would match as one
# expression and fail to compile.
_WHOLE_EXPRESSION = re.compile(r"^\s*\{\{((?:(?!\}\}).)+)\}\}\s*$", re.DOTALL)


class UndefinedInput(Exception):
    """A workflow referenced something the run's context does not contain."""


def slugify(value: str) -> str:
    """`Tony's Pizza & Grill` -> `tonys-pizza-grill`.

    Slack channel names allow lowercase letters, digits, hyphens and
    underscores only, and cap at 80 characters.

    Apostrophes are dropped rather than treated as separators: `tonys-pizza`
    is the channel name a human would have picked, `tony-s-pizza` is not.
    """
    text = unicodedata.normalize("NFKD", str(value))
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    text = re.sub(r"['’`]", "", text)
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text[:80]


def _build_env() -> SandboxedEnvironment:
    env = SandboxedEnvironment(undefined=StrictUndefined)
    env.filters["slugify"] = slugify
    return env


_env = _build_env()


# ------------------------------------------------------------- context helpers


def _owners_for(services: list[str]) -> list[str]:
    """Department owners to invite, deduplicated, in a stable order."""
    mapping = get_agency_config().get("owners", {})
    seen: list[str] = []
    for service in services:
        owner = mapping.get(service)
        if owner and owner not in seen:
            seen.append(owner)
    for owner in get_agency_config().get("always_invite", []):
        if owner not in seen:
            seen.append(owner)
    return seen


def _document_checklist_for(keys: list[str], group: str = "client") -> list[dict]:
    """Which files and accesses this particular subject actually has to supply.

    `group` selects the half of `config.documents` to read: a client varies on
    the services they bought, a hire on their employment type. Same shape, same
    resolution, one declaration site — the alternative was a second helper that
    would have drifted from this one the first time either changed.

    A client who didn't buy Google Ads should never be chased for Ads access,
    and a contractor should never be asked for a W-4 — the item that isn't on
    the list is as much a feature as the one that is.
    """
    cfg = get_agency_config().get("documents", {}).get(group, {})
    checklist: list[dict] = list(cfg.get("always", []))
    per_key = cfg.get("per_key", {})
    for key in keys:
        for doc in per_key.get(key, []):
            if not any(existing["kind"] == doc["kind"] for existing in checklist):
                checklist.append(doc)
    return checklist


def build_context(run_payload: dict, step_outputs: dict[str, Any]) -> dict:
    """The namespace every workflow expression is evaluated against."""
    return {
        **run_payload,
        "payload": run_payload,
        "config": get_agency_config(),
        "steps": {
            key: {"output": output} for key, output in step_outputs.items()
        },
        "owners_for": _owners_for,
        "document_checklist_for": _document_checklist_for,
        "slugify": slugify,
    }


# ------------------------------------------------------------------ rendering


def render_value(value: Any, context: dict) -> Any:
    """Recursively render a YAML value against the context."""
    if isinstance(value, str):
        match = _WHOLE_EXPRESSION.match(value)
        if match:
            expression = match.group(1).strip()
            # Native type preserved: lists stay lists, ints stay ints.
            result = _env.compile_expression(expression, undefined_to_none=False)(**context)
            # StrictUndefined raises on *use*, and returning a value is not a
            # use — so a typo'd field would sail through as an Undefined object
            # and reach an adapter. Fail here instead: a folder named "None" is
            # worse than a run that stops.
            if isinstance(result, Undefined):
                raise UndefinedInput(f"`{expression}` is not defined in this run's context")
            return result
        if "{{" in value:
            return _env.from_string(value).render(**context)
        return value
    if isinstance(value, dict):
        return {k: render_value(v, context) for k, v in value.items()}
    if isinstance(value, list):
        return [render_value(v, context) for v in value]
    return value


def evaluate_condition(expression: str | None, context: dict) -> bool:
    """Evaluate a `when:` guard. Absent means 'always run'."""
    if expression is None:
        return True
    return bool(_env.compile_expression(expression, undefined_to_none=False)(**context))
