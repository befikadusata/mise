# 03 — Data Model

SQLite in WAL mode. Nine tables. The schema is deliberately small — the moment
orchestration state needs a migration framework, the design has drifted.

## Schema changes without a migration framework

`CREATE TABLE IF NOT EXISTS` does nothing to a database that already exists, so
a column added after first release never reaches a running deployment. The
symptom is `no such column` for whoever pulled and restarted against an existing
volume — and a fresh clone never reproduces it.

`app/db.py` closes that gap with about forty lines and one rule: **`schema.sql`
is the only place a column is declared.** At boot the file is loaded into an
in-memory database and compared against the real one column by column; anything
missing is added. There is no list of migrations to keep in sync, because a
second place to declare a column is a second place to forget one, and that kind
of drift fails silently.

It is additive by construction and refuses everything it cannot reproduce
faithfully — a primary key, a `UNIQUE` column, a `NOT NULL` column with no
default. Losing `runs.event_key`'s UNIQUE index would turn the webhook dedupe
guarantee into a coincidence, so that case stops the process rather than
starting it wrong. Column sync also runs *before* index creation: an older
database missing an indexed column also lacks the index, and `CREATE INDEX`
would otherwise fail on the missing column before the sync could fix it.

This is not a migration framework and must not grow into one. It cannot rewrite
data, drop a column, or change a type. A change needing any of those is the
signal that the schema has outgrown SQLite-as-a-file — a decision to take
deliberately, not one to smuggle in through this function.

## Orchestration core

### `runs`

One row per workflow execution.

| Column | Type | Notes |
|---|---|---|
| `id` | TEXT PK | ULID — sortable, no coordination needed |
| `workflow` | TEXT | `client_onboarding` \| `employee_onboarding` |
| `workflow_version` | INTEGER | Pinned at creation; editing a workflow never mutates in-flight runs |
| `event_key` | TEXT **UNIQUE** | `sha256(workflow, source, source_event_id)` — the webhook dedupe guarantee |
| `status` | TEXT | `pending` \| `running` \| `waiting` \| `succeeded` \| `failed` \| `needs_attention` |
| `payload_json` | TEXT | The validated intake payload |
| `subject_ref` | TEXT | Client or employee identifier, for the tracker view |
| `created_at` / `updated_at` / `completed_at` | TEXT | ISO-8601 UTC |

The unique index on `event_key` is load-bearing: it is what makes webhook
redelivery a no-op rather than a second onboarding.

`waiting` is `needs_attention`'s argument applied to time. A run whose
provisioning is green and whose only open steps are document reminders days away
is neither finished nor in flight, and letting it read `running` for nine days
would teach an operator to discount the word — which costs them the runs that
really are stuck ([ADR-0009](adr/0009-documents-and-scheduled-steps.md)). A step
parked on a retry backoff does *not* count: that run is recovering from an
error, not waiting on a date.

### `steps`

One row per step per run, materialised at intake so the whole plan is visible
before anything executes.

| Column | Type | Notes |
|---|---|---|
| `id` | TEXT PK | |
| `run_id` | TEXT FK → runs | |
| `step_key` | TEXT | Matches the `id:` in the workflow YAML |
| `adapter` / `action` | TEXT | e.g. `monday` / `create_item` |
| `depends_on_json` | TEXT | Array of `step_key` |
| `status` | TEXT | `pending` \| `running` \| `succeeded` \| `failed` \| `skipped` |
| `idempotency_key` | TEXT | Deterministic — see [05](05-reliability.md#level-2--step-level-idempotency) |
| `inputs_json` / `output_json` | TEXT | Rendered inputs; adapter result |
| `attempt` | INTEGER | 0-based |
| `max_attempts` | INTEGER | From workflow or adapter default |
| `rate_limit_deferrals` | INTEGER | Counted separately — see below |
| `next_attempt_at` | TEXT | Backoff schedule, *or* a start time set at intake by `after_days:`; NULL when ready now |
| `claimed_by` / `claimed_at` | TEXT | Worker lease, for crash recovery |

`rate_limit_deferrals` is a second counter rather than a reuse of `attempt`
because a vendor rate limit is not the step's fault: charging it an attempt
would let one throttled minute exhaust a step's entire budget. It still needs
its own ceiling, or a permanently throttled account produces a step that defers
forever and alerts nobody.

Index on `(status, next_attempt_at)` — the claim query's only access path. It is
also, unchanged, what makes scheduled steps work: a document reminder is a row
that becomes claimable on a date rather than after a failure, and the worker
cannot tell the difference ([ADR-0009](adr/0009-documents-and-scheduled-steps.md)).

`skipped` is a first-class status, not an absent row. A step whose `when:`
condition was false should be visible in the timeline as *deliberately not run*,
because "why didn't the ads task get created?" is a real support question and
"the client didn't buy ads" should be the answer the dashboard gives.

### `step_attempts`

Append-only. One row per vendor call, successful or not.

| Column | Type | Notes |
|---|---|---|
| `id` / `step_id` / `attempt_no` | | |
| `request_json` | TEXT | Redacted — see below |
| `response_status` | INTEGER | HTTP status |
| `response_json` | TEXT | Truncated at 16 KB |
| `error_class` | TEXT | `retryable` \| `terminal` \| `rate_limited` |
| `latency_ms` | INTEGER | Feeds the p50/p95 tiles |
| `created_at` | TEXT | |

This table is why the dashboard can answer "what exactly did we send Monday when
it 400'd" without redeploying with more logging. Secrets are redacted on write by
a shared allowlist serialiser, not by hoping nobody logs a token — tokens,
`Authorization` headers, and anything matching the credential key list are
replaced with `***` before the row is inserted.

## The idempotency ledger

### `remote_refs`

The single most important table in the system.

| Column | Type | Notes |
|---|---|---|
| `idempotency_key` | TEXT **PK** | Deterministic from run + step + inputs |
| `adapter` / `resource_type` | TEXT | `monday` / `item` |
| `remote_id` | TEXT | The vendor's ID for the object we created |
| `output_json` | TEXT | The adapter's full result, not just the ID |
| `created_at` | TEXT | |

Before any create-type call, **the worker** checks this table. A hit means the
object already exists from a previous attempt — the call is skipped and the
stored result is returned as though it had just succeeded. This is what turns
Monday's absent idempotency guarantee into one we provide ourselves.

Two details that look incidental and are not:

- **The lookup lives in the worker, not in each adapter.** An adapter that
  forgets to check is an adapter that creates duplicates, and "every author
  remembers" is not a mechanism. Only actions that actually created something
  write a ref, so the check is uniform and needs no per-adapter opt-in.
- **`output_json` stores the whole result.** A replayed step has to hand its
  dependents exactly what the original call produced —
  `steps.drive_folder.output.subfolders` is templated by later steps, so a
  short-circuit that returned only an ID would break everything downstream.

## Document collection

### `documents`

| Column | Type | Notes |
|---|---|---|
| `id` / `run_id` | | |
| `kind` | TEXT | `gbp_owner_access`, `w4`, `signed_offer`, `brand_assets`, … |
| `required` | BOOLEAN | Drives the "N outstanding" count, and what gets chased |
| `status` | TEXT | `pending` \| `received` \| `verified` \| `rejected` |
| `file_ref` / `file_name` / `file_url` | TEXT | Where it went in Drive. Mise never holds the bytes |
| `verification_json` | TEXT | The assist's triage hint — advisory only, and the only column `app/verification.py` can write |
| `reminders_sent` / `reminded_at` | | How many times we have chased this one, and when |
| `review_note` | TEXT | Why it was sent back. Shown to the client |
| `received_at` / `verified_at` / `verified_by` | TEXT | Human identity on approval |

```
pending ──upload──> received ──verify──> verified
   ^                                │
   └──────────── reject ────────────┘
```

**`rejected` is not terminal.** A W-4 signed on the wrong line is still a form
we need, so it returns to the outstanding list and the chase sequence picks it
up again. A document that is neither in nor being asked for is exactly the
silent gap this project exists to close — and the reviewer's reason goes to the
client, because "rejected" with no reason produces the same wrong document
twice.

**The file lives in Drive, not here.** The upload endpoint streams it through
the `drive` adapter into the run's own folder and stores only the reference: a
free host has no disk that survives a deploy, and a second copy of a client's
signed agreement is a second thing to secure, back up and eventually leak
([ADR-0009](adr/0009-documents-and-scheduled-steps.md)).

`verified_by` is never `system`, and the code refuses a blank name. The AI
verification step flags a document as *probably missing a signature block* or
*probably the wrong form year*; a person still clicks approve. See
[06 — AI features](06-ai-features.md#3-document-verification-assist).

## Reporting

### `client_metrics`

One row per client per month per metric. Long format, not wide, so adding a
metric doesn't require a migration.

| Column | Notes |
|---|---|
| `client_id` / `period` (`2026-07`) / `metric_key` / `value` | |
| `client_name` | Denormalised on purpose — see below |
| `unit` | `%`, `$`, `stars`, or null. Only where the number is ambiguous without one; the label already says "views" |
| `source` | `manual` \| `sheet` \| `gbp_api` \| `meta_api` — provenance matters |
| `validated_by` / `validated_at` | The human gate before anything reaches the model |

`client_name` sits on the metric row rather than in a `clients` table because
Mise does not own the client list — Monday does (open question 2 in
[01](01-problem-and-scope.md#open-questions)). Metrics arrive as rows from a
sheet the team already maintains, and inventing a client master record here
would create a second source of truth for something we are not the system of
record for.

### `reports`

| Column | Notes |
|---|---|
| `id` / `client_id` / `period` | Unique together — one report per client per month |
| `client_name` | As above |
| `status` | `draft` \| `blocked` \| `needs_review` \| `flagged` \| `approved` \| `rejected` |
| `run_id` | The run that produced it; how *regenerate* becomes *replay* |
| `prompt_version` | Which locked template produced it — reproducibility |
| `driver` / `model` | `mock`/`mock-model` by default, `ollama`/`qwen3:4b` locally, `openai_compatible`/`llama-3.1-8b-instant` on Groq — the same report may be regenerated on a different backend, so both are recorded |
| `fallback_reason` | Set only when `driver` is `offline_drafter`: why the real one didn't run. Stored rather than logged, because the person who needs to know a draft was written by a template is the reviewer reading it ([ADR-0008](adr/0008-hosted-demo-shape.md)) |
| `input_metrics_json` | Exactly what the model was given |
| `output_text` | The draft, never overwritten |
| `edited_text` | What the human actually sent, when it differs |
| `validation_json` | The deterministic check's verdict, flags, and evidence |
| `reviewed_by` / `reviewed_at` | Never `system` |

Two statuses carry most of the meaning. **`blocked`** is written *before* the
model is called and means the run refused: a required metric was missing or
unvalidated, and the flags say which. **`flagged`** means a draft exists and
failed a check — the text is still stored, because hiding it would defeat the
check.

Storing `input_metrics_json` alongside the output is deliberate: when an owner
disputes a number in a recap, the answer has to be retrievable, not
reconstructed. Keeping `edited_text` next to `output_text` also gives a free
quality signal — the edit distance between them is the "how usable is the AI
output" metric from [01](01-problem-and-scope.md#how-success-is-measured).

## Operations

### `dead_letters`

| Column | Notes |
|---|---|
| `id` / `run_id` / `step_id` | |
| `reason` | Final error classification |
| `payload_json` | Everything needed to replay |
| `resolved_at` / `resolved_by` / `resolution` | `replayed` \| `manual` \| `wont_fix` |

### `rate_budget`

Tracks Monday's complexity points and daily call count per rolling window so the
adapter can pre-emptively slow down rather than discovering the limit by getting
a 429 in the middle of provisioning a client board.

| Column | Notes |
|---|---|
| `adapter` / `window_start` / `calls` / `complexity_points` | |
