"""Locked, versioned prompt templates.

A prompt that lives in a Python string is a prompt nobody can diff, review, or
reproduce. These live in `prompts/*.yaml`, are addressed by version, and the
version is stored on every report they produce (docs/06-ai-features.md).

Substitution is a literal `{{name}}` replace rather than `str.format` or Jinja:
a prompt is prose that legitimately contains braces, quotes, and percent signs,
and a template engine that chokes on the text it is rendering is a failure mode
this file does not need.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from .config import get_settings

_VERSION = re.compile(r"^[a-z0-9_]+\.v\d+$")


class PromptError(Exception):
    """The prompt template is missing or malformed. Raised at load."""


@dataclass(frozen=True)
class Prompt:
    version: str
    system: str
    user: str

    def render(self, **fields: str) -> dict[str, str]:
        """The two messages, with `{{name}}` placeholders filled in.

        Unfilled placeholders raise. A recap addressed to `{{client_name}}` is
        the kind of thing that gets noticed by the client rather than by us.
        """
        rendered = {"system": self.system, "user": self.user}
        for name, value in fields.items():
            placeholder = "{{" + name + "}}"
            rendered = {k: v.replace(placeholder, str(value)) for k, v in rendered.items()}

        for part in rendered.values():
            if leftover := re.search(r"\{\{(\w+)\}\}", part):
                raise PromptError(
                    f"{self.version}: no value supplied for '{leftover.group(1)}'"
                )
        return rendered


@functools.lru_cache
def get(version: str) -> Prompt:
    if not _VERSION.match(version or ""):
        # Also the path-traversal guard: the version names a file.
        raise PromptError(f"malformed prompt version '{version}' (expected e.g. 'report.v1')")

    path = Path(get_settings().prompts_dir) / f"{version}.yaml"
    if not path.exists():
        raise PromptError(f"no prompt template at {path}")

    raw = yaml.safe_load(path.read_text()) or {}
    for key in ("version", "system", "user"):
        if key not in raw:
            raise PromptError(f"{path.name}: missing '{key}'")
    if raw["version"] != version:
        # The file declares its own version so a rename cannot silently detach a
        # stored `prompt_version` from the text that produced it.
        raise PromptError(
            f"{path.name}: declares version '{raw['version']}' but was loaded as '{version}'"
        )

    return Prompt(version=version, system=raw["system"].strip(), user=raw["user"].strip())


# ---------------------------------------------------------------- formatting


def display_value(value: float, unit: str | None) -> str:
    """How a metric is written for both the model and the reviewer.

    One function, because the number the model was given and the number the
    reviewer sees next to the draft have to be the same string. Two formatters
    would eventually disagree, and the whole point of the review screen is that
    it shows what actually went in.
    """
    unit = (unit or "").strip()

    if unit == "%":
        text = f"{value:,.1f}%"
    elif unit in ("$", "USD"):
        text = f"${value:,.0f}" if float(value).is_integer() else f"${value:,.2f}"
    elif float(value).is_integer():
        text = f"{int(value):,}"
    else:
        text = f"{value:,.1f}"

    if unit and unit not in ("%", "$", "USD"):
        text = f"{text} {unit}"
    return text


def metric_lines(metrics: list[dict]) -> str:
    """The metric block dropped into the user message."""
    return "\n".join(f"- {m['label']}: {m['display']}" for m in metrics)


def period_label(period: str) -> str:
    """'2026-07' -> 'July 2026'. What a restaurant owner calls a month."""
    months = (
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    )
    try:
        year, month = period.split("-")
        return f"{months[int(month) - 1]} {year}"
    except (ValueError, IndexError):
        return period
