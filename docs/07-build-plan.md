# 07 — Build Plan

Budget: **2–3 focused days.** The plan is ordered so that stopping at the end of
any milestone leaves something demonstrable, and the reliability work — the part
that actually differentiates this — happens before the polish.

## Milestone 1 — Skeleton that runs end to end (~4h)

- FastAPI app, SQLite schema, Docker Compose (app + mock API server).
- Mock API server speaking Monday GraphQL, Slack Web API, and Drive v3 shapes,
  with env-driven failure injection (`MOCK_FAIL_MONDAY_CREATE_ITEM=500`),
  latency, and rate-limit simulation.
- Intake webhook: HMAC verify, dedupe on `event_key`, materialise steps, 202.
- Worker loop: claim → execute → record. Happy path only.
- `client_onboarding.yaml` with the real RMG service list.

**Demoable:** `curl` a webhook, watch nine steps go green in the database.

## Milestone 2 — Reliability (~6h)

The core of the project. Nothing here is optional.

- `remote_refs` ledger + step idempotency keys.
- Search-before-create in the Monday, Drive, and Slack adapters.
- Error classification, exponential backoff with jitter, `Retry-After` honouring.
- Dead-letter queue + Telegram alerting (with per-error cooldown).
- `rate_budget` tracking against Monday's complexity and daily call limits.
- `make prove-idempotency` — the scripted proof from
  [05](05-reliability.md#verifying-it).

**Demoable:** force a 500 on step 4, watch it retry and recover. Fire the same
webhook five times concurrently and prove one board exists.

## Milestone 3 — Dashboard (~5h)

- Run list with health tiles; run detail with the step timeline.
- Per-attempt request/response inspector (redacted).
- Manual retry and replay buttons.
- Client onboarding tracker view: N of M complete, outstanding documents.
- `/health` and `/metrics`.

**Demoable:** the whole system is now legible to someone who isn't reading the
code — which is the actual point of a dashboard.

## Milestone 4 — Employee onboarding + documents (~3h) — **built, last**

Taken after milestones 5 and 6 rather than before them. See
[If time runs short](#if-time-runs-short) for why it was cut first and what
changed.

- `employee_onboarding.yaml` on the same engine. Proves the engine is an engine.
- Document collection: checklist per workflow, upload endpoint, status
  transitions, scheduled reminders at D+2/D+5/D+9.

Three things are worth knowing about how it came out, all recorded in
[ADR-0009](adr/0009-documents-and-scheduled-steps.md):

**The second workflow needed no code at all.** `employee_onboarding.yaml` uses
only adapters and actions client onboarding already used — a test asserts that,
so the claim cannot quietly stop being true. It varies on employment type rather
than purchased services, and the variation decides *tax forms*: a contractor is
never asked for an I-9 or a W-4, and three of its steps skip. The one thing the
workflow wanted and did not get was due dates relative to the start date, which
is an adapter input (`due_on:`) rather than an engine change — writing this
without touching `app/` was the point, so it is recorded rather than smuggled in.

**Reminders are steps, not a scheduler.** `after_days:` sets `next_attempt_at`
at intake and the existing claim query does the rest, so a chase inherits retry,
dead-lettering, alerting, the attempt inspector and replay. Each reminder reads
the outstanding list when it runs, so a client who sent everything on day 1 is
never chased — and the run records the reminder that *wasn't* sent, which is the
version of the feature somebody can be asked about later.

**A run waiting on a date is not a run in flight.** Nine days of `running`
teaches an operator to discount the word. Runs whose only open steps are
scheduled report `waiting` — and introducing that status stranded every reminder
until the worker's claim query learned about it, which a live run caught and a
test is now named after.

**Demoable:**

```bash
make demo-employee     # the second workflow, same engine
make demo-contractor   # 3 steps skip; a W-9 replaces the I-9 and W-4
make documents         # what every open collection is still waiting for
```

Locally and on the hosted demo a day is worth a second, so D+2/D+5/D+9 plays out
in nine seconds — the production schedule on a compressed clock, not a second
schedule.

## Milestone 5 — AI report generator (~4h) — **built**

- `client_metrics` seeded at boot with realistic figures for three demo clients,
  for *last month* rather than a date frozen into the repo.
- Locked, versioned prompt template (`prompts/monthly_report.v1.yaml`), its
  version stored on every draft it produces.
- `llm` adapter: `mock` (bundled, default) + `ollama` (local) +
  `openai_compatible` (Groq hosted), with token-budget reservation against the
  shared `rate_budget` table.
- Deterministic post-generation validation: numeric containment, length bounds,
  banned phrases — no second model call.
- Review UI with the input metrics beside the draft; save/approve/reject, and
  the edit distance tracked as a quality signal.

Built as a **workflow on the existing orchestrator** rather than a new pipeline,
which is what gives it retry, dead-lettering, alerting and replay for free —
`workflows/monthly_report.yaml`, three steps: deterministic gate → model →
deterministic check.

One departure from the plan above: the default driver is the **bundled mock
model**, not Ollama. Ollama pulls ~2.5 GB before it answers anything, and
`docker compose up` had to produce a real report without that wait. The mock
speaks the same OpenAI protocol Groq does, so the demo runs the hosted code
path; it is a template filler and the README says so.

**Demoable:**

```bash
make report                  # a recap generated from validated metrics
make report-blocked          # a metric is missing → it refuses, and says which
make report-hallucination    # the model invents a number → the check catches it
```

The second is the better demo, and the third is the one that shows *why* the
check is arithmetic rather than another model.

## Milestone 6 — Ship (~3h) — **built**

- README with a 60-second quickstart.
- Deploy to a **Render free web service** with `MOCK_MODE=true` and the `llm`
  adapter on **Groq's free tier**; seed demo data on boot (no persistent disk).
- Fallback drafting so the demo degrades honestly if a free tier throttles.
- Re-verify every free tier in [ADR-0007](adr/0007-open-source-stack.md) before
  sending the link — the table has a shelf life.
- Short screen recording, in case the reviewer doesn't run it.
- ADRs finalised.

Three departures from the plan above, all recorded in
[ADR-0008](adr/0008-hosted-demo-shape.md):

**One container, not two.** A free web service is a single container, so the
mock vendor server is mounted inside the app process at `/mock-api` and the
adapters reach it over loopback. Two free services would sleep independently,
and the first request after an idle period would wake the app into vendor calls
against a container that had not booted yet.

**The fallback is not a cached report.** A stored example shown under a
different client's name is a fabricated client report — the one outcome this
project exists to prevent. Instead the same offline drafter that backs the
local demo writes from *this* request's metrics, is labelled `offline_drafter`
on the review page, alerts, and passes the same validation.

**Re-verifying the free tiers found a real error.** Groq publishes limits per
*model*, not per provider: `llama-3.3-70b-versatile` allows 1,000 requests/day
where `llama-3.1-8b-instant` allows 14,400. The ADR had quoted the 8B numbers
while implying any model. The hosted demo now runs the 8B model deliberately,
for durability — which is only defensible because the guardrail is arithmetic
rather than model judgement, and that was already the argument.

**Demoable:**

```bash
make verify-deploy MISE_URL=https://<the-link>   # 27 checks against the live instance
```

## If time runs short

Cut in this order, and say so in the README rather than quietly shipping less:

1. **Intake normaliser** (AI feature 2) — nice, not load-bearing. Cut, and it
   stayed cut: an account manager confirms its output anyway, so nothing this
   project claims depends on it. The design is in [06](06-ai-features.md#2-intake-normaliser).
2. **Document verification assist** (AI feature 3) — same, and cut for the same
   reason. Built afterwards, because the role description asks for document
   collection *and verification* and collection alone only answers half of it.
   It cost a prompt, a guard, and one column that was already in the schema.
3. **Employee onboarding** — one YAML file; cheap to add later, and its absence
   doesn't undermine any claim the project makes. **Cut first, built last.**
   Milestone 5 was taken ahead of it because the role is *AI Automation
   Engineer* and a project with no AI in it was the bigger gap, and
   `monthly_report.yaml` already demonstrated the "second workflow, same engine,
   zero branching" property. Building it last turned out to be the better test
   of that claim: the report workflow was designed alongside the engine, while
   this one was written against a finished, frozen one — and needed nothing
   added to it.
4. **Scheduled reminders** — the collection tracking still works without them.
   Built, in the end, and they cost one field on a step rather than a scheduler.

**Never cut:** idempotency, retry/DLQ, the dashboard's failure view. Those are
the project. A polished happy path with no failure story is the demo this
project was specifically designed not to be.

## Definition of done

- [x] `docker compose up` works from a clean clone with **no credentials and no
      accounts** — including the AI report generator, via the bundled mock model
      (or a real local one with `--profile llm`).
- [x] `make prove-idempotency` passes (15 checks).
- [x] A deliberately failed step is visible, alerted, and replayable from the UI.
- [x] Three workflows — client onboarding, employee onboarding, and the monthly
      report — run on the same orchestrator with no branching in the engine.
      `employee_onboarding.yaml` was written last, against a finished engine,
      and needed no adapter, no action and no code: a test asserts that every
      step it declares was already reachable from client onboarding.
- [x] A report generates; a report with missing metrics refuses to, and says which.
- [x] Documents are collected end to end: a checklist per subject, an upload
      that lands in Drive rather than on a disk that will not survive a deploy,
      a human sign-off, and a D+2/D+5/D+9 chase that stops chasing when there is
      nothing left to chase — and records that it stopped.
- [x] Uploads are triaged as they arrive by an AI assist that can flag an
      unsigned form and cannot sign one off: one advisory column, a
      deterministic guard over the model's answer, no offline fallback where a
      guess would be indistinguishable from a reading, and no ability to reach
      `status` or `verified_by` at all.
- [x] Real credentials in `.env` switch adapters to live APIs without code
      changes. Verified for real on the `llm` adapter: pointed at
      `api.groq.com` with a deliberately invalid key, it produced a genuine 401
      from Groq, classified it as `auth`, recorded the exchange in the attempt
      inspector, and degraded to a labelled offline draft — no code change, one
      environment variable. The provisioning adapters are verified against the
      mock's byte-identical request shapes rather than live accounts, which is
      the limit of what can be claimed without an agency's credentials.
- [x] **Total spend to build, run, and host: $0.** No credit card entered
      anywhere. Free tiers re-verified 2026-08-04 against the providers' own
      published tables; two numbers had moved and the ADR records both.
- [x] Every design doc matches what was actually built. Where it doesn't, the doc
      is updated — a design document that quietly diverges from the system is
      worse than none. Four corrections were made rather than papered over: the
      Anthropic driver ADR-0007 claimed existed was never written; the
      cached-example fallback it specified was replaced with something honest;
      the `find_existing()` base-class contract ADR-0004 claimed enforces
      search-before-create does not exist, and that layer is convention backed by
      per-adapter tests; and [02](02-architecture.md#dashboard) still described a
      hand-rolled form parser that document upload had already replaced. The
      first two were found while writing the docs, the last two by re-reading
      them against the code — which is the argument for doing that on a schedule
      rather than once.
