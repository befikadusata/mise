# ADR-0008 — The hosted demo is one container, and degrades in the open

**Status:** Accepted · **Date:** 2026-08-04

## Context

The deliverable is a link somebody can click. Locally, Mise is two containers —
the app and a mock vendor server it makes real HTTP calls to — and the mock is
not decoration: it is what makes the reliability demos runnable, because
[ADR-0002](0002-adapter-seam.md) puts the mock/real switch in the base URL so
the adapters run their production code path either way.

The free tier that hosts it is **one web service, no persistent disk, asleep
after fifteen minutes** ([ADR-0007](0007-open-source-stack.md)). Three things
have to survive that, and none of them survives by accident:

1. Two containers do not fit in one web service. Running the mock as a second
   free service means a second thing that sleeps on its own schedule — a
   reviewer would wake the app, click "run onboarding", and watch every vendor
   call time out against a service that hasn't booted yet.
2. An empty database on every wake means an empty dashboard, which is the worst
   possible first screen for a project whose whole argument is legibility.
3. A free LLM tier will eventually refuse: quota exhausted, key expired, or
   simply rate-limited at the moment somebody clicks.

## Decision

### 1. The mock vendor server is mounted inside the app process

When `MOCK_EMBEDDED=true`, `mock.server:app` is mounted at `/mock-api` and the
adapters point at `http://127.0.0.1:${PORT}/mock-api`. No adapter changes. It is
the same base-URL substitution `MOCK_MODE` already is, which is the only reason
this is acceptable rather than a special case for the demo.

**The calls stay real HTTP over loopback** rather than short-circuiting into the
ASGI app in memory. An in-memory shortcut would be faster and would skip
serialisation, status classification, timeout handling, and the `Retry-After`
parsing — which is to say it would skip most of the code the demo exists to
show. A hosted demo that proves less than the local one is a worse demo, and
saving a millisecond on a mock is not a reason to build one.

Locally it stays two containers. That shape is more honest about what talks to
what, and keeping both costs one boolean.

### 2. Demo data is seeded at boot, not committed as a fixture

`SEED_DEMO_DATA=true` writes three clients' metrics for *last month*, computed
from today's date rather than frozen in the repository. A demo that says
"July 2026" forever is a demo that visibly rotted; one that always reports on
last month reads as a system that is running.

One of the three clients is deliberately incomplete — a missing metric and an
unvalidated one — because the refusal is the most interesting thing the report
generator does and it needs something to refuse.

### 3. When the model can't be reached, draft offline and say so

`app/drafting.py` composes a recap from the supplied metrics with no model at
all. It backs both the offline default and the hosted fallback, and when it
runs in place of a provider the report records `driver = offline_drafter` with
the reason, the review page carries a banner saying the text is a template, and
an operator alert fires.

Three properties make this a degradation rather than a lie:

- **The numbers are this client's numbers.** It writes from the request's own
  metrics, not from a saved example. An earlier draft of ADR-0007 proposed a
  cached report; that would have shown one client's stored paragraph in answer
  to a question about a different client, which is precisely the failure this
  project is built to prevent.
- **It is not exempt from validation.** The draft goes through the same numeric
  containment, length, and banned-phrase checks as a model's, and a test asserts
  it passes them. A fallback that would be flagged is not a fallback.
- **It alerts.** The step *succeeds*, so nothing turns red and nothing
  dead-letters — which is exactly why silence here would be dangerous. A key
  that expired six weeks ago would otherwise hide behind a stream of perfectly
  acceptable drafts, and the first symptom anyone noticed would be that the
  writing got worse.

**When** it engages is a per-class decision, because each failure class spends
retries differently:

| Class | Behaviour | Why |
|---|---|---|
| `auth` | Degrade immediately | Terminal by classification — there is no second attempt to wait for, and a rejected key will not fix itself |
| `rate_limited` | Wait if the vendor named a window ≤30s, degrade otherwise | Four seconds is worth waiting for a real model. A rate limit never consumes an attempt, so waiting for attempts to run out means waiting through twenty deferrals |
| `retryable` | Degrade only on the final attempt | The real model on attempt two beats a template on attempt one |
| `terminal` | Never degrade | A malformed request is a bug to fix, and answering it with a template deletes the signal that says so |

## Consequences

**Good.** One free service, one URL, and every `make` target works against it
unchanged — including the mock's failure-injection endpoint, so a reviewer can
break the hosted demo on purpose and watch it dead-letter. The AI feature works
with no API key at all, which means the link cannot be broken by a quota. The
fallback's decision table is unit-tested, so "it degrades gracefully" is a
claim with tests behind it rather than a sentence in a README.

**Bad.** `/mock-api/_mock/failures` is publicly reachable on the hosted demo, so
a stranger can inject a permanent vendor failure and leave it there. That is a
deliberate trade — the failure demo is the most valuable thing to be able to run
against a link — and the blast radius is a demo instance with a wipeable
database and `POST /mock-api/_mock/reset`. It would be wrong for anything else.

Loopback HTTP costs a real round trip through the local network stack per vendor
call, which is invisible against a 500 ms worker poll and would not be against
a real workload.

The offline drafter's prose is noticeably flat. It is meant to be: it is a
template, it is labelled as one, and nobody should mistake reading it for
evaluating the AI feature.

## Rejected alternatives

**Two free web services.** Free, and it keeps the local shape. Rejected because
they sleep independently: the first request after fifteen minutes idle wakes the
app, which then makes vendor calls to a container that is still booting. The
demo would fail intermittently in a way that looks exactly like the reliability
problems this project claims to have solved.

**Short-circuit the mock in memory (ASGI transport).** Faster, no port
involved. Rejected because it skips serialisation, status classification and
error handling — the hosted demo would stop exercising the production code path,
which is the entire premise of [ADR-0002](0002-adapter-seam.md).

**A cached example report as the fallback.** What ADR-0007 originally
specified. Rejected once it was concrete: a stored paragraph shown under a
different client's name is a fabricated client report, which is the one outcome
this system is built to make impossible.

**Ship without a fallback and let it dead-letter.** Defensible — a dead letter
is honest, alerted, and replayable, and it is still available via
`LLM_FALLBACK_ENABLED=false`. Rejected as the default because the most likely
visitor is someone clicking a link months from now, and "the report generator
is in the dead-letter queue" is a true statement that teaches them nothing about
the system.
