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
    # Which attempt this is, zero-based, and how many the workflow allows.
    # Almost every adapter ignores both — retrying is the worker's job, not
    # theirs. The `llm` adapter is the exception: "this is the last attempt and
    # the provider still isn't answering" is the moment it degrades to an
    # offline draft rather than dead-lettering a report nobody gets to read.
    attempt: int = 0
    max_attempts: int = 1

    @property
    def final_attempt(self) -> bool:
        return self.attempt + 1 >= self.max_attempts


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
