# ADR-0005 — AI output that reaches a client passes a human first

**Status:** Accepted · **Date:** 2026-08-03

## Context

The monthly report generator writes copy that goes to a restaurant owner under
RMG's name. Language models produce fluent, confident, occasionally wrong text —
and the wrongness that matters here isn't grammatical, it's a plausible number
that nobody supplied.

There is real pressure the other way. The whole point is eliminating repetitive
work, and a review step keeps a human in the loop for every report. That is a
legitimate objection, not a strawman.

## Decision

Every generated report enters `needs_review`. A person edits or approves before
anything sends. In addition, three things constrain the model before a human ever
sees the draft:

- It receives only metrics a human has already validated (`validated_by IS NOT NULL`).
- It has no tools and no retrieval — it cannot go find a number.
- A deterministic post-check asserts every number in the output appears in the
  input, with the offending sentence highlighted when it doesn't.

## Consequences

**Good.** A fabricated metric cannot reach a client through this path. The
numeric containment check catches the specific failure mode that matters, without
a second model call to grade the first one. Storing `edited_text` next to
`output_text` yields a free quality signal — heavy editing across many reports
means the prompt is wrong, and the dashboard surfaces that instead of everyone
assuming it's fine.

**Bad.** The time saving is "45 minutes of writing becomes 5 minutes of review,"
not "45 minutes becomes zero." Real, and smaller than the version of this feature
that auto-sends.

## Why the trade is right anyway

The failure is asymmetric. A review step costs five minutes per client per month.
A fabricated statistic in a recap sent to a paying restaurant owner costs trust
that took months to build, and it is discovered by the client rather than by us.
Under that asymmetry the gate is obviously correct at the outset — 90% of the
saving with none of the tail risk.

## Revisit when

There's enough history to know the real error rate. If a few hundred reports show
near-zero substantive edits and no containment flags, auto-send for established
clients with an audit sample becomes a defensible next step. That is a decision
to make from data, not from optimism — and it is
[RMG's call, not mine](../01-problem-and-scope.md#open-questions).
