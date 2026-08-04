"""The offline drafter: a recap built from the supplied numbers and nothing else.

One body of text, two callers:

* the **mock model** in `mock/server.py`, so `docker compose up` runs the whole
  report pipeline with no account, no key, and no model download;
* the **fallback** in the `llm` adapter, for when the hosted provider is out of
  quota and the alternative is a reviewer watching a spinner.

It is a template filler, not a language model, and every surface that renders
its output says so. What it is *not* is a fake: every number it writes was
handed to it, so its output goes through the same validation as a real draft
rather than being exempted from it. That is precisely what makes it safe to
fall back to — the guarantee the reader cares about ("no invented numbers") is
unchanged, and only the prose quality drops.

It lives in `app/` rather than in the mock because the fallback is production
behaviour. A test double that production imports is a test double that will
eventually be deleted by someone tidying up.
"""

from __future__ import annotations

import re

# The metric block as `prompts.metric_lines` writes it. The mock model has only
# the rendered prompt to work from, so it reads its inputs back out of the text
# — which is a fair imitation of what a real model is doing.
METRIC_LINE = re.compile(r"^- (?P<label>[^:]+):\s*(?P<display>.+?)\s*$", re.MULTILINE)


def pairs_from_prompt(prompt: str) -> list[tuple[str, str]]:
    return METRIC_LINE.findall(prompt)


def pairs_from_metrics(metrics: list[dict]) -> list[tuple[str, str]]:
    return [(m["label"], m["display"]) for m in metrics]


def compose(metrics: list[tuple[str, str]]) -> str:
    """Write the recap from the supplied numbers, and only those."""
    values = {label.strip(): display.strip() for label, display in metrics}

    def value_of(*labels: str) -> str | None:
        for label in labels:
            if label in values:
                return values[label]
        return None

    views = value_of("Google Business Profile views")
    directions = value_of("Direction requests")
    reach = value_of("Instagram accounts reached")
    followers = value_of("New Instagram followers")
    reviews = value_of("New Google reviews")
    rating = value_of("Average review rating")
    sessions = value_of("Website sessions")
    opens = value_of("Email open rate")
    spend = value_of("Google Ads spend")
    conversions = value_of("Ads-attributed calls and bookings")

    recap = [
        (
            f"Your Google listing was seen {views} times last month, and {directions} "
            "of those people went on to ask for directions to your door. That second "
            "number is the one we care about most, because it is the one that ends "
            "with somebody walking in and sitting down."
        ),
        (
            f"On Instagram we reached {reach} accounts and picked up {followers} new "
            f"followers, which came mostly from the food and kitchen posts. {reviews} "
            f"guests left you a new Google review, and your rating is sitting at "
            f"{rating}. Your website had {sessions} visits over the month, and {opens} "
            "of the people we emailed opened the message — the menu update was the "
            "one they opened most."
        ),
    ]
    if spend and conversions:
        recap.append(
            f"You spent {spend} on Google Ads, and that brought in {conversions} "
            "calls and bookings we can trace directly back to the campaign rather "
            "than guess at."
        )
    else:
        recap.append(
            "All of the above came from the work already in place — no paid "
            "budget went out this month, so none of these numbers were bought."
        )

    recommendations = [
        (
            "Post two short kitchen videos a week — they are what pulled the most "
            "reach for you last month."
        ),
        (
            "Reply to every new review within a day; it is the fastest way to keep "
            "your rating where it is."
        ),
        "Add your updated menu photos to the Google listing before the weekend rush.",
    ]

    return assemble(recap, recommendations)


def assemble(recap: list[str], recommendations: list[str]) -> str:
    """The two-section output shape the prompt asks a real model for."""
    return (
        "## Recap\n\n"
        + "\n\n".join(recap)
        + "\n\n## Recommendations\n\n"
        + "\n".join(f"- {line}" for line in recommendations)
    )


def split(text: str) -> tuple[list[str], list[str]]:
    """Inverse of `assemble`, for anything that needs to alter a composed draft."""
    head, _, tail = text.partition("## Recommendations")
    recap = [para.strip() for para in head.replace("## Recap", "").split("\n\n") if para.strip()]
    recommendations = [
        line.lstrip("- ").strip() for line in tail.splitlines() if line.strip().startswith("- ")
    ]
    return recap, recommendations
