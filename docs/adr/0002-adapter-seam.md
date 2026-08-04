# ADR-0002 — The mock/real seam is the HTTP base URL

**Status:** Accepted · **Date:** 2026-08-03

## Context

A reviewer must be able to clone the repo and watch a real onboarding run without
holding Monday.com, Slack, or Google Workspace credentials. But the same code
has to work against the real APIs, or the demo is theatre.

The usual approach is an interface with two implementations — `MondayAdapter` and
`FakeMondayAdapter`. It has a specific failure mode: the fake drifts from the
real one, passes tests the real one would fail, and the bugs it hides are exactly
the vendor-behaviour bugs that matter (GraphQL 200-with-errors, `name_taken`,
`storageQuotaExceeded`).

## Decision

One adapter implementation per platform, always making real HTTP requests with
real request shapes and real response parsing. The only thing that changes
between modes is the **base URL**:

```
MONDAY_API_URL=http://mock:9000/monday/v2     # default
MONDAY_API_URL=https://api.monday.com/v2      # with credentials
```

The bundled mock server is a real HTTP service that speaks the documented
request and response formats, including error shapes, and can be told to inject
failures, latency, and rate-limit responses.

## Consequences

**Good.** The code path under test is the production code path — serialisation,
error classification, retry logic, and rate-limit handling are all exercised for
real. Failure injection becomes a first-class feature rather than a test-only
mock behaviour, which is what makes the reliability demo possible. Swapping to
production is an environment variable.

**Bad.** The mock server is a real component to build and keep honest. If it
diverges from vendor behaviour, it lies convincingly.

**Mitigation.** The mock implements the specific documented behaviours from
[04 — Integrations](../04-integrations.md) — GraphQL errors at HTTP 200,
`{"ok": false}` from Slack, `storageQuotaExceeded` from Drive, `retry_in_seconds`
from Monday — with a comment linking each back to the source doc. Its job is to
be wrong in the same ways the real APIs are, not to be convenient.
