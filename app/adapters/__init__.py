"""Adapter registry.

The orchestrator resolves `adapter` + `action` from workflow YAML here and knows
nothing else about any vendor. Adding an integration is a new module plus one
line in this table.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from . import drive, llm, local, monday, reporting, slack
from .base import AdapterError, ErrorClass, Result


@dataclass(frozen=True)
class StepContext:
    """What an adapter action is allowed to know about its run."""

    run_id: str
    step_id: str
    step_key: str
    payload: dict


Action = Callable[[dict, StepContext], Awaitable[Result]]

REGISTRY: dict[str, dict[str, Action]] = {
    "monday": monday.ACTIONS,
    "slack": slack.ACTIONS,
    "drive": drive.ACTIONS,
    "email": local.EMAIL_ACTIONS,
    "documents": local.DOCUMENT_ACTIONS,
    "llm": llm.ACTIONS,
    "reports": reporting.ACTIONS,
}


def resolve(adapter: str, action: str) -> Action:
    if adapter not in REGISTRY:
        raise AdapterError(ErrorClass.TERMINAL, f"unknown adapter '{adapter}'")
    if action not in REGISTRY[adapter]:
        raise AdapterError(
            ErrorClass.TERMINAL,
            f"unknown action '{action}' for adapter '{adapter}' "
            f"(have: {', '.join(sorted(REGISTRY[adapter]))})",
        )
    return REGISTRY[adapter][action]


__all__ = ["REGISTRY", "AdapterError", "ErrorClass", "Result", "StepContext", "resolve"]
