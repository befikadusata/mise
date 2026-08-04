# ADR-0006 — v1 reads metrics from a validated store, not live platform APIs

**Status:** Accepted · **Date:** 2026-08-03

## Context

The obvious design for automated reporting pulls metrics live from Google
Business Profile, Meta, Google Ads, and the ESP on the 1st of each month. It is
also the design that doesn't work on day one:

- **GBP** requires a manual, per-project access approval before granting *any*
  quota. Unapproved projects sit at 0 QPM. The application gates on managing a
  verified profile active 60+ days with a website listed. Auth is OAuth 2.0
  because the data is user-owned — so a consent flow and refresh-token storage,
  not a service-account key.
- **Meta** and **Google Ads** need OAuth, app review, and per-client access
  grants from each restaurant.

Lead time is days to weeks, and it is gated on approvals from third parties and
on clients granting access — none of which is engineering work.

## Decision

v1 reads from `client_metrics`, populated from a source the team already
controls (manual entry or a maintained sheet), with `source` and `validated_by`
recorded per row. Live API pulls are v2, with the seam already present: a new
adapter writes rows with `source = 'gbp_api'` and nothing downstream changes.

## Consequences

**Good.** The reporting pipeline is demonstrable immediately, and it exercises
the parts that are actually hard — prompt design, validation, review workflow,
provenance. Metrics carry a human validation stamp, which is a prerequisite for
the [ADR-0005](0005-human-review-gate.md) guarantee anyway, so the manual step
isn't purely a stopgap. Provenance is tracked from day one rather than
retrofitted when someone asks where a number came from.

**Bad.** There is still a manual data-entry step per client per month. This is
the least automated part of the system, and the report path is only half-finished
until it goes.

## Migration path

1. Apply for GBP API access **now** — the clock is external, so it should start
   before anything depends on it.
2. Build the `gbp_api` adapter writing into the same table.
3. Flip `source` per metric per client as approvals land. Partial migration works
   by design; there is no cutover.
4. `validated_by` becomes `system` for API-sourced rows — with the deliberate
   consequence that [ADR-0005](0005-human-review-gate.md)'s review gate carries
   more weight once a human is no longer touching the numbers on the way in.

The general principle: **when an external approval is on the critical path,
design around it and start the clock.** Blocking a build on someone else's queue
is a scheduling failure dressed up as an architecture decision.
