# 02 — Architecture

## Design principles

1. **The run is durable, the worker is disposable.** All orchestration state
   lives in the database. Kill the process mid-run and it resumes on restart.
2. **Adapters are the only code that knows about a vendor.** Everything above
   the adapter layer deals in `create_folder`, not in Drive's `files.create`.
3. **Every mutating call is idempotent at the application level**, because
   [none of the upstream APIs guarantee it](05-reliability.md#the-core-problem).
4. **Workflows are data, not code.** Adding a service line to the onboarding
   flow is a YAML edit that a non-engineer can review in a PR.
5. **Runs without credentials.** The default configuration points every adapter
   at a bundled mock server so a reviewer can `docker compose up` and watch a
   real run — including a real failure and recovery — in under a minute.

## Component map

```
                    ┌─────────────────────────────────────────────┐
   Typeform /       │  FastAPI app (single process)               │
   Google Form ────▶│                                             │
   submission       │  ┌───────────┐                              │
                    │  │  intake   │ verify → map → dedupe → 202  │
                    │  └─────┬─────┘                              │
                    │        │ writes run + steps                 │
                    │        ▼                                    │
                    │  ┌───────────┐    ┌──────────────────────┐  │
                    │  │  SQLite   │◀──▶│  orchestrator loop   │  │
                    │  │  (WAL)    │    │  claim → exec → log  │  │
                    │  └─────┬─────┘    └──────────┬───────────┘  │
                    │        │                     │              │
                    │        │                     ▼              │
                    │        │          ┌──────────────────────┐  │
                    │        │          │      adapters        │  │
                    │        │          │ monday  slack  drive │  │
                    │        │          │ email   documents    │  │
                    │        │          │ telegram   llm       │  │
                    │        │          └──────┬────────┬──────┘  │
                    │        │                 │        │         │
                    │  ┌─────▼─────┐           │        │         │
                    │  │ dashboard │           │        │         │
                    │  │  + API    │           │        │         │
                    │  └───────────┘           │        │         │
                    │  ┌───────────┐           │        │         │
                    │  │ reporting │───────────┼────────┘         │
                    │  └───────────┘           │                  │
                    └──────────────────────────┼──────────────────┘
                                               │
        ┌──────────────────────────────────────┴──────────────┐
        │  provisioning adapters                              │  always live
        │  (monday · slack · drive · email)                   │  ├─ telegram
        │                                                     │  │  (alerts —
        │   MOCK_MODE=true          MOCK_MODE=false           │  │   real even
        │        │                        │                  │  │   in mock)
        │  ┌─────▼──────┐      ┌──────────▼──────────┐        │  └─ llm
        │  │ mock API   │      │ api.monday.com      │        │     (ollama
        │  │ server     │      │ slack.com/api       │        │      local, or
        │  │ + failure  │      │ googleapis.com/drive│        │      local, or
        │  │            │      │                     │        │      groq free)
        │  │ injection  │      │ (real credentials)  │        │
        │  └────────────┘      └─────────────────────┘        │
        └─────────────────────────────────────────────────────┘
```

Note the asymmetry: **provisioning is mocked by default, alerting is real by
default.** A reviewer running the demo sees the Monday/Slack/Drive trail against
the mock server *and* gets an actual Telegram message when a step dead-letters.
The alert being genuinely real is what makes the failure demo land — see
[ADR-0007](adr/0007-open-source-stack.md).

One process, one file-backed database, two Docker services (app + mock API).
That is the entire operational surface.

## Request lifecycle

### 1. Intake

`POST /webhooks/intake/{workflow}`

```
├─ Verify HMAC-SHA256 signature over the raw body       → 401 on mismatch
├─ Verify timestamp within ±5 minutes                   → 401 on replay
├─ Compute event_key = sha256(source, source_event_id)
├─ INSERT INTO runs ... ON CONFLICT(event_key) DO NOTHING
│    └─ conflict? → 200 { run_id, status: "duplicate" }   (idempotent redelivery)
├─ Load workflow definition, evaluate `when:` conditions
├─ Materialise the step DAG into the `steps` table (status=pending)
└─ 202 Accepted { run_id }                              (< 50 ms, no I/O to vendors)
```

Returning fast and doing zero vendor I/O in the request path is deliberate:
Typeform and Google Forms both retry on timeout, and a slow handler turns one
submission into three runs.

`/forms/{provider}/{workflow}` is the same path with two steps in front of it,
because no form vendor sends the canonical payload: the provider's own signature
scheme is verified first, then the submission's answers are mapped onto workflow
inputs and its option labels translated into the slugs `when:` tests. Everything
from `event_key` onwards is shared — a form submission and a hand-signed webhook
produce the same run (`app/forms.py`,
[ADR-0010](adr/0010-form-intake-bridge.md)).

### 2. Orchestration

The worker loop runs every 500 ms:

```
├─ Claim ready steps: pending, dependencies satisfied, next_attempt_at <= now
│    (UPDATE ... SET status='running', claimed_by=? WHERE id IN (...) — atomic)
├─ For each claimed step:
│    ├─ Render inputs from the run payload + prior step outputs
│    ├─ Check remote_refs for this step's idempotency_key
│    │    └─ hit? → skip the vendor call, reuse the stored remote id
│    ├─ Call the adapter
│    ├─ Record a step_attempt row (request, response, latency, outcome)
│    └─ Success  → status=succeeded, persist remote ref, unblock dependents
│       Retryable → attempt++, next_attempt_at = backoff(), status=pending
│       Terminal  → status=failed, write dead_letter, alert
└─ Recompute run status from its steps
```

Steps run concurrently when the DAG allows it — Drive folder creation and Slack
channel creation have no dependency on each other and shouldn't be serialised.

### 3. Reporting

Not a second pipeline — **the same one**. `workflows/monthly_report.yaml` is
three steps on the orchestrator above, triggered by `POST /api/reports` (or the
dashboard button, or a scheduler on the 1st):

```
├─ metrics_gate  reports.load_metrics   deterministic
│    ├─ Load the month's metrics for the client
│    └─ Refuse if any required one is missing or unvalidated  ← no gap-filling
├─ draft         llm.generate           the only non-deterministic step
│    ├─ Render the locked, versioned prompt template
│    ├─ Reserve an LLM token budget; defer if the rate window is spent
│    └─ mock (bundled) / ollama (local) / groq (hosted), server-side
└─ review_gate   reports.store_draft    deterministic
     ├─ Numeric containment, length bounds, banned phrases
     ├─ Persist with status=needs_review or flagged, plus everything needed
     │  to reproduce it: prompt_version, driver, model, input metrics
     └─ Telegram the account manager a review link
```

Because it is a workflow, the refusal at the gate is an ordinary dead letter: it
alerts, it carries the missing metric names, and it replays with one click once
the number lands. None of that was written for the report generator
([06](06-ai-features.md)).

## Workflow definition format

`workflows/client_onboarding.yaml` — this is the file a non-engineer can read:

```yaml
name: client_onboarding
version: 4
inputs:
  required: [client_name, location, services, primary_contact_email]

steps:
  - id: drive_folder
    adapter: drive
    action: create_folder
    inputs:
      name: "{{ client_name }}"
      subfolders: [Contracts, Brand Assets, Photography, Reports, Ad Creative]

  - id: monday_board
    adapter: monday
    action: create_board_from_template
    label: "Project board with the onboarding checklist"   # what a client sees
    inputs:
      name: "{{ client_name }} — {{ location }}"
      template_id: "{{ config.monday.client_template_id }}"

  - id: task_social
    adapter: monday
    action: create_item
    depends_on: [monday_board]
    when: "'social_media_management' in services"
    inputs:
      board_id: "{{ steps.monday_board.output.board_id }}"
      group: onboarding
      name: "Build content calendar + platform audit"
      owner: "{{ config.owners.social }}"
      due_in_days: 3

  # ... one block per service line, each gated on `when:`

  - id: slack_channel
    adapter: slack
    action: create_channel
    inputs:
      name: "client-{{ client_name | slugify }}"
      invite: "{{ owners_for(services) }}"

  - id: slack_kickoff
    adapter: slack
    action: post_message
    depends_on: [slack_channel, monday_board, drive_folder]
    inputs:
      channel: "{{ steps.slack_channel.output.channel_id }}"
      text: |
        :tada: *{{ client_name }}* ({{ location }}) is onboarded.
        • Monday board: `{{ steps.monday_board.output.board_id }}`
        • Drive folder: {{ steps.drive_folder.output.url }}

  - id: welcome_sequence
    adapter: email
    action: schedule_sequence
    inputs:
      to: "{{ primary_contact_email }}"
      sequence: client_welcome     # D+0 welcome, D+1 docs request, D+3 kickoff call

  - id: request_documents
    adapter: documents
    action: open_collection
    inputs:
      checklist: "{{ document_checklist_for(services) }}"
      remind_on_days: [2, 5, 9]

  - id: remind_documents_d5
    adapter: documents
    action: send_reminder
    depends_on: [request_documents]
    after_days: 5          # scheduled at intake; no scheduler involved
    internal: true         # real work, but not the client's business
    inputs:
      to: "{{ primary_contact_email }}"
      day: 5
```

`workflows/employee_onboarding.yaml` runs on the same engine with a genuinely
different step list — Workspace account, equipment, department tool access,
payroll enrolment, a per-hire Slack channel, and a paperwork checklist that
varies on employment type. It was written **after** the engine was finished and
needed nothing added to it: every adapter and action it uses was already
reachable from client onboarding, which a test asserts so the claim cannot
quietly lapse.

The two flows differ where the domains differ. Client onboarding varies on
purchased services; employee onboarding varies on employment type, and that
variation decides tax forms — a contractor is never asked for an I-9 or a W-4,
and their equipment, payroll and buddy steps skip.

Adding a service line to onboarding is a YAML block. That property is the whole
reason for the indirection; without it this is just a Python script with a
webhook bolted on.

Two rules the interpreter enforces, both for the same reason — the plan has to
be knowable before any vendor is touched:

- **`when:` may reference run inputs and `config`, never another step's output.**
  Conditions are evaluated at intake, which is what lets every step — including
  the ones deliberately not running — exist as a row before execution starts.
- **`inputs:` may reference anything**, including prior step outputs, because
  they are rendered at execution time. An expression that resolves to nothing
  fails the step rather than rendering empty: a Drive folder named `None` is
  worse than a run that stops.

`label:` is optional and display-only. `task_gbp` is the right name for a step
in YAML and the wrong thing to show a restaurant owner watching their
onboarding, so the plain-language version is declared next to the step rather
than reverse-engineered from the id in a template. It is not stored on the step
row — runs pin `workflow_version`, and a label that changed after the run
started is a display concern, not a historical fact worth freezing. `internal:`
is display-only in the same way: it keeps a step off the client's tracker
without changing anything about how it runs.

`after_days:` is the one field that changes *when* rather than *what*. It sets
the step's `next_attempt_at` at intake, and the worker's existing claim query
does the rest — a document reminder is an ordinary step that happens to become
claimable on Thursday, which is why it retries, dead-letters, alerts and replays
like every other step ([ADR-0009](adr/0009-documents-and-scheduled-steps.md)).
`SCHEDULE_DAY_SECONDS` scales what a day is worth, so the demo watches nine days
pass in nine seconds without a second, shorter schedule to keep in sync.

## Dashboard

Server-rendered HTML. No framework, no build step — Jinja templates, one
stylesheet, and a 60-line script.

| Route | Purpose |
|---|---|
| `GET /` | Recent runs, health tiles, Monday budget bar, open dead letters |
| `GET /runs/{id}` | Step timeline with per-attempt request/response detail |
| `POST /steps/{id}/retry` | Re-queue one step |
| `POST /runs/{id}/replay?mode=failed\|all` | Re-queue the failed steps, or every step |
| `GET /onboarding/{run_id}` | Client-facing progress tracker: N of M complete, outstanding documents |
| `POST /onboarding/{run_id}/documents/{id}` | The client sends us a file. Straight to Drive, synchronously |
| `POST /documents/{id}/review` | Verify or send back, with a person's name on it |
| `GET /reports` | Every report and its validation state; every client with metrics on file |
| `GET /reports/{id}` | The review screen: draft, the metrics it was given, validation flags |
| `POST /reports/generate` | Request a report for one client and period |
| `POST /reports/{id}/review` | Save edits, approve, or reject |
| `GET /health` · `GET /metrics` | Liveness and operational counters |

The per-attempt request/response detail is the feature that makes this a
maintainable system rather than a black box. "Troubleshoot workflow failures"
means being able to see the exact payload that got a 400 without adding logging
and waiting for it to happen again.

Four decisions in that table are load-bearing:

**Every query lives in `app/reads.py`**, and both the HTML pages and the JSON
API render its output. A dashboard that computes "succeeded" differently from
`/api/runs` is a dashboard nobody trusts the moment the two disagree, and one
test asserts they never can.

**Retry and replay are form posts, not `fetch` calls.** They work with
JavaScript disabled, because a control that only exists in JS is missing exactly
when the page is being loaded over a bad connection at 11pm. Each redirects
(303) with a message rather than rendering a result, so a refresh after acting
does not re-submit it.

**Live updates re-render on the server.** The page re-fetches itself and swaps
the regions marked `data-swap`; there is one implementation of every "failed or
just retrying" rule. A JSON-driven client renderer would be a second one, free
to drift. The server also decides when to *stop*: `data-poll` is absent once
nothing can change without a human, so a finished run costs nothing to leave
open on a free-tier instance.

**The inspector does no redaction and must not need to.** Payloads are redacted
on write by `app/redaction.py`, so there is no path by which a credential
reaches the page without already being in the database. That is the property
worth testing, and `test_dashboard.py` tests it through the real write path
rather than a hand-written fixture.

### Two audiences, two pages

`/runs/{id}` and `/onboarding/{id}` render the same run for different readers.
The operator view shows adapter names, idempotency keys, `when:` expressions and
raw vendor payloads. The client view shows none of them: plain-language step
labels declared in the workflow YAML, skipped steps omitted entirely rather than
greyed out — a client who didn't buy ads should not see an "ads" line inviting a
question — and a failed step that reads "our team is on it", because the
operator already got the alert and the client cannot act on a Monday 500.

The tracker is keyed by run rather than by client name: a client can legitimately
be onboarded twice (a second location, a re-signed contract), and a URL that
silently shows the wrong one is worse than a long URL. A real deployment reaches
it through a signed link in the welcome email; the demo link is unauthenticated
and says so.

One dependency note, because it shaped a design and then outlived its own
reason. Starlette's `request.form()` asserts on `python-multipart` even for
urlencoded bodies, so the replay selector and the review textarea were first
built to avoid it — the mode rides in the query string, and the review body was
parsed with three lines of `urllib.parse.parse_qs`. Document upload settled it
the other way: a file input has no urlencoded equivalent, and hand-rolling a
multipart parser to dodge the standard one is the wrong kind of frugal. With the
dependency present, `request.form()` reads both (`app/dashboard.py`). The mode
stays in the query string — a two-value choice does not need a body — but that
is now a preference rather than a constraint. The forms are still ordinary HTML
forms that work without JavaScript.

## Deployment

**Locally:** two containers by default — app and mock API server — plus a SQLite
volume. `docker compose up` and everything works offline with no account
anywhere. Ollama sits behind a compose profile (`docker compose --profile llm up`)
because it pulls ~2.5 GB on first run, and a reviewer who wants to watch an
onboarding run should not wait for a model download to do it.

**Hosted demo:** the same image on a **Render free web service** (no credit card;
Fly.io and Koyeb no longer offer free tiers to new signups), described by
`render.yaml` in the repository root. `MOCK_MODE=true`, so the public demo never
touches live agency credentials, and the `llm` adapter points at **Groq's free
tier** — a 512 MB instance cannot host a local model, and the 8B model's 14,400
requests/day means the demo still works months after it ships. No credit card,
no paid dependency ([ADR-0007](adr/0007-open-source-stack.md)).

A free web service is **one container**, so there is nowhere to put the second
one. The mock vendor server is mounted inside the app process at `/mock-api`
(`MOCK_EMBEDDED=true`) and the adapters call it over loopback — still real HTTP,
still the production code path, just a different base URL. Two free services
would sleep independently, and the first request after an idle period would wake
the app into vendor calls against a container that has not booted
([ADR-0008](adr/0008-hosted-demo-shape.md)).

```
        local                              hosted (Render free)
 ┌──────────────┐  HTTP  ┌────────┐   ┌──────────────────────────┐
 │ app  :8080   │───────▶│ mock   │   │ app  :$PORT              │
 │ + worker     │        │ :8081  │   │ + worker                 │
 └──────┬───────┘        └────────┘   │   │ HTTP via 127.0.0.1    │
        │                             │   └──▶ /mock-api  (mount) │
   mise-data volume                   └──────────────────────────┘
                                          ephemeral disk, reseeded
```

Render free instances have **no persistent disk**, so SQLite is ephemeral there
and demo data is reseeded on boot for *last month*, computed from today rather
than frozen in the repo. That is stated rather than engineered around — a demo
has no state worth surviving a restart. Real durability means Render's free
Postgres tier, which the repository layer already accommodates
([ADR-0003](adr/0003-sqlite-and-polling-worker.md)).

They also **spin down after 15 minutes idle**, so the first request pays a
30–60s cold start. `scripts/verify_deployment.py` times it and prints it, along
with every other claim the README makes about the hosted instance — running that
against the URL is the last step before the link goes anywhere.

Configuration is entirely environment variables — see
[ADR-0002](adr/0002-adapter-seam.md) for why the mock/real switch lives at the
HTTP base-URL level rather than behind an interface with two implementations,
and [ADR-0007](adr/0007-open-source-stack.md) for the full licence and cost
audit.
