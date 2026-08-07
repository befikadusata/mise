# 05 — Reliability

> *"Our clients trust us to deliver every time."* — RMG core value

An automation that provisions a client board twice is worse than one that doesn't
run at all: the first creates cleanup work and looks unprofessional, the second
just gets noticed. This document is the part of the design that earns the word
"reliable."

## The core problem

Retries are not an edge case — they are the normal operating mode of a webhook
system:

- Typeform and Google Forms **retry on timeout or non-2xx**. One submission can
  legitimately arrive three times.
- The worker can crash between the vendor call succeeding and the local status
  write committing.
- A human can click *Replay* on a run that partially succeeded.

And **none of the three write APIs Mise calls provide idempotency keys.** Monday
explicitly documents no dedupe mechanism for `create_item`. Drive allows
duplicate folder names in the same parent. Slack is the only one that helps, by
returning `name_taken` — which the adapter exploits.

So idempotency has to be built, at two levels.

## Level 1 — Run-level dedupe

`event_key = sha256(workflow || source || source_event_id)`, with a **UNIQUE
index** on `runs.event_key`.

The workflow is in the key because "we have already processed this submission"
is a claim about a submission *to something*. Leaving it out means a client
intake and an employee intake that happen to share an event ID collapse into one
run, and the second is answered with a duplicate response naming a run it has
nothing to do with. That is not hypothetical — it happened the first time two
demos were fired in the same second.

```sql
INSERT INTO runs (id, event_key, ...) VALUES (?, ?, ...)
ON CONFLICT(event_key) DO NOTHING;
```

Zero rows affected means this webhook has been seen. Return `200` with the
existing `run_id` and do nothing else. The database enforces it, so there is no
race between two concurrent deliveries of the same event.

If the source doesn't supply a stable event ID, the key falls back to
`sha256(canonical_json(payload))` — same guarantee, slightly coarser (a genuine
duplicate submission of an identical form within the dedupe window collapses to
one run, which is the desired behaviour anyway).

## Level 2 — Step-level idempotency

Every step computes a key from three deterministic components:

```
idempotency_key = sha256(run_id || step_key || canonical_json(rendered_inputs))
```

The key is computed at execution rather than at intake, because inputs may
reference prior step outputs and those are not known until the dependency
succeeds. It is deterministic all the same: `run_id` and `step_key` are fixed at
intake, and the rendered inputs are stable because every value they derive from
is itself pinned — a dependency's output cannot change once it has succeeded,
since the ledger below guarantees it is never recreated. So attempt 1 and
attempt 4 of the same step produce the same key.

`canonical_json` sorts keys before hashing, so two renders that differ only in
dict ordering do not produce two different keys — which would silently defeat
the whole mechanism.

Before any create-type adapter call:

```
ref = remote_refs.get(idempotency_key)
if ref:
    return ref.output             # already created — no vendor call at all
result = adapter.call(...)
transaction:
    remote_refs.insert(idempotency_key, result.remote_id, result.output)
    steps.update(status='succeeded', output=result.output)
```

The ledger write and the status update share one transaction, so a crash leaves
them consistent.

That check runs in **the worker**, not inside each adapter. An adapter that
forgets to consult the ledger is an adapter that creates duplicates, and "every
author remembers" is not a mechanism. Actions that create nothing — posting a
message, scheduling an email sequence — write no ref, so they never hit and are
simply re-executed on replay. That is the right behaviour: re-posting is cheap,
re-provisioning is not.

The ledger stores the adapter's **whole result**, not just the remote ID.
Dependents template against things like
`steps.drive_folder.output.subfolders`, so a short-circuit that returned only an
ID would satisfy the idempotency requirement and break the run anyway.

### Closing the last gap

There remains a window: the vendor call succeeds, then the process dies before
the transaction commits. The object exists remotely with no local record. On
replay, the ledger is empty and the adapter would create a second one.

**Search-before-create** closes it. Create-type adapter actions first query for an
existing object matching a natural key:

| Adapter | Natural key | Method |
|---|---|---|
| Monday board | Board name within the workspace | `boards` query, paged, filtered client-side |
| Monday item | Item name within `(board_id, group_id)` | `items_page` query, walked by cursor |
| Drive folder | Folder name within `parents[0]` | `files.list` with a `name = '…' and '…' in parents` query |
| Slack channel | Channel name | `name_taken` error → paged `conversations.list` lookup |

Cost: one extra read per create. Benefit: the "zero duplicate remote objects"
number in [01](01-problem-and-scope.md#how-success-is-measured) is a guarantee
rather than a hope. That trade is obviously correct — reads are cheap and
duplicate client boards are embarrassing.

#### The search has to cover everything

Only Drive lets us filter server-side. Monday offers no name filter on either
`boards` or `items_page`, and Slack none on `conversations.list`, so those three
are client-side scans over a listing — and a scan is only as good as the part of
the list it saw. One unpaginated page was the first shape of this code and it was
wrong in the way that matters most here: past the page size the search answers
"no such board", the create it was guarding runs, and the result is exactly the
duplicate client board this whole section exists to prevent. The bug would also
be invisible until the workspace grew, which is the worst time to find it.

So each of the three walks its vendor's own paging — Monday's `boards` by 1-based
`page` and a short page as the terminator, `items_page` by opaque cursor, Slack by
`response_metadata.next_cursor` — and the mock server pages the same way, so the
adapters are exercised against something that actually makes them iterate.

The walks are bounded (5,000 boards, 25,000 items on one board, 10,000 channels),
and **reaching a ceiling is a terminal failure, not a licence to create**: we
cannot say the object is absent, so the step dead-letters with its request
attached and a person decides. A wrong answer that looks like success is the one
outcome this layer is not allowed to produce.

When a search finds an existing object, the step's output carries
`adopted: true`. The dashboard needs to distinguish "provisioned this" from
"found this already there"; they look identical otherwise.

### Crash recovery

A step still marked `running` when the process starts was claimed by a process
that no longer exists — this deployment runs exactly one worker
([ADR-0003](adr/0003-sqlite-and-polling-worker.md)), so there is nobody else it
could belong to. The worker therefore returns **every** in-flight step to the
queue at boot rather than waiting out the lease, which would otherwise freeze a
killed run for two minutes with no error to explain it. The lease sweep still
runs each tick, for the case boot cannot see: a second worker that dies while
this one keeps running.

Reclaiming is safe precisely because the interrupted vendor call *may* have
succeeded: the ledger catches the case where the result was recorded, and
search-before-create catches the case where it wasn't.

### Verifying it

The demo includes a scripted proof, because a reliability claim without a test is
marketing. `make prove-idempotency` runs the four routes to a duplicate and
asserts that none of them produces one:

```bash
make prove-idempotency
# 1. POST the same intake webhook 5x concurrently      -> 1 run, 4 duplicates
# 2. Force a 500 on Monday via the mock; let it retry  -> recovers on attempt 2
# 3. SIGKILL the worker with steps in flight, restart  -> reclaimed, adopted
# 4. Replay the entire run from scratch (mode=all)     -> every create short-circuits
# 5. Assert: exactly 1 board, 1 folder tree, 1 channel, N items — N = services bought
```

Step 3 is a `docker compose kill`, not a `restart`: a graceful stop lets the
worker drain what it is holding, which was never the case in doubt. It also
submits a **new** run rather than replaying the old one — a replay would
short-circuit on the ledger and make no vendor calls at all, leaving nothing in
flight to interrupt and nothing proved. A fresh run has a new `run_id` and
therefore new idempotency keys, so it cannot lean on the ledger: that step tests
search-before-create on its own.

Replay has two modes for the same reason. `failed` is the operational one — fix
the token, replay, and only the dead-lettered step and its blocked dependents
run again. `all` resets even the successful steps, so the whole workflow
re-executes and the vendor state must come out unchanged. The second is not how
anyone would operate the system; it is how the ledger gets proved.

## Retry policy

Errors are classified, not blanket-retried. Retrying a 400 forever is a bug that
looks like resilience.

| Class | Examples | Action |
|---|---|---|
| `retryable` | 500–504, connection reset, timeout | Exponential backoff, up to `max_attempts` |
| `rate_limited` | Monday `ComplexityException`, Slack `ratelimited`, HTTP 429 | Backoff to **the value the API gave us** (`retry_in_seconds` / `Retry-After`), not our own guess. Doesn't consume an attempt |
| `terminal` | 400, 401, 403, 404, validation failures | Straight to dead letter. No retry — the payload will never become valid on its own |
| `auth` | 401/403 | Terminal **and** raises a distinct alert; a bad token is an ops problem, not a data problem |

Backoff: `min(2^attempt * 2s, 300s)` with ±25% jitter, clamped again afterwards
so the ceiling is a real ceiling. Default `max_attempts = 5`, overridable per
step in the workflow YAML.

The jitter matters more than it looks: without it, a run with six parallel Monday
steps that all hit a rate limit retries all six in lockstep, hits the limit again,
and converges on a thundering herd against a 1,000-call daily budget.

When the vendor names its own interval, that number is used instead — and the
jitter is applied **upward only**, so we never return earlier than we were told
to while still not returning all at once.

Because `rate_limited` doesn't spend an attempt, it gets its own ceiling
(20 deferrals). Without one, an account that is throttled indefinitely produces
a step that defers forever and alerts nobody — the failure mode that looks
exactly like everything working.

A step waiting on backoff goes back to `pending` with `next_attempt_at` set, not
to `failed`; the run is still in progress. Its error class and message stay on
the row, so a step sitting in the future is legible in the dashboard rather than
looking merely slow.

## Dead letter queue

After the final attempt, the step is written to `dead_letters` with everything
needed to replay, and:

1. The run moves to `needs_attention` (not `failed` — it may be partially
   successful, and the distinction changes what a human does next).
2. A **Telegram alert** fires with the client name, failing step, error class,
   and a deep-link button to the run. Alerts are deduplicated per
   `(run_id, step_id, error_class)` with a cooldown, because an alerting system
   that floods during an incident is one people mute.
3. The dashboard DLQ counter increments.

Telegram rather than Slack here is deliberate: alerting needs to work for anyone
who clones the repo, and a bot token takes sixty seconds versus a Slack workspace
and app install ([ADR-0007](adr/0007-open-source-stack.md)). It means the failure
demo is genuinely real — the reviewer's phone buzzes — even though the
provisioning it reports on ran against a mock server.

With no token configured the driver falls back to logging, so the failure demo
still runs on a clean clone with zero credentials. The durable record is the
`dead_letters` row either way: an alert is a notification, not storage. Alerting
never raises, either — a failure in the code that reports problems must not take
down the worker that was trying to report one.

Every dead letter is replayable from the dashboard. Because of step-level
idempotency, replaying a run whose first six steps succeeded re-executes only the
seventh — the earlier six short-circuit on their ledger entries.

A replay resets `started_at`; a retry does not. The distinction matters for what
the timeline reports: across retries a step's duration should cover every attempt
*and* the backoff between them, because that is how long the step actually took
to succeed. A replay is not another attempt at the same execution — it is a new
one, and carrying the old start forward would report a 300ms step as having
taken the forty minutes since it first ran.

One related detail in the audit trail: a single action can make several calls —
search, then create — and only the last one carries the error. Stamping the
failure onto all of them would tell the inspector that a search which returned
`200` had failed, which is the kind of wrong that costs an hour.

This is what "monitor and maintain existing automations / troubleshoot workflow
failures" looks like when it's built rather than promised.

## Rate budget management

The `rate_budget` table tracks, per adapter and rolling window: calls made,
complexity points consumed, and daily call count.

The Monday adapter reads the `complexity { after }` field returned on writes and
records the remaining budget. When projected consumption for a run exceeds the
remaining daily allowance, steps are deferred rather than attempted — a scheduled
onboarding that completes 20 minutes late is strictly better than one that burns
the day's remaining API quota and blocks every other client's automation.

The same table and the same pre-flight check cover the LLM, on a different
dimension: Groq's free tier is **6,000 tokens per minute**, so the binding
constraint is tokens in a rolling minute rather than calls in a day. The check
happens before the call, so a batch of month-end reports **queues instead of
fanning out** — a recap that generates a minute late is invisible, a 429 halfway
through the batch is not. Adapters with no published limit are never deferred:
inventing a budget we cannot justify would produce delays nobody can explain.

## Webhook security

- **HMAC-SHA256** over the raw request body, compared in constant time.
- **Timestamp within ±5 minutes**, so a captured request can't be replayed later.
- Signature verified **before** JSON parsing — don't parse untrusted input you
  haven't authenticated.
- The shared secret is env-only and redacted from every logged payload by the
  same allowlist serialiser used for `step_attempts`.

## Observability

`GET /metrics` returns operational counters; the dashboard renders them as tiles.

| Metric | Alert threshold |
|---|---|
| `runs_total{status}` | — |
| `run_duration_seconds{quantile}` | p95 > 300s |
| `steps_failed_total{adapter,error_class}` | any `auth` class, immediately |
| `dead_letters_open` | > 0 for more than 15 min |
| `adapter_latency_ms{adapter,quantile}` | p95 > 5000ms |
| `rate_budget_remaining{adapter}` | < 20% of daily |
| `worker_last_tick_at` | > 60s ago — the worker is wedged |

That last one is the one people forget. A worker that has silently stopped
claiming steps produces no errors at all; the only symptom is that nothing
happens, which is indistinguishable from "no work to do" unless you measure it.
