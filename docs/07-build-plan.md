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

## Milestone 4 — Employee onboarding + documents (~3h) — **deferred**

Taken after milestone 5 rather than before it. See
[If time runs short](#if-time-runs-short) for why.

- `employee_onboarding.yaml` on the same engine. Proves the engine is an engine.
- Document collection: checklist per workflow, upload endpoint, status
  transitions, scheduled reminders at D+2/D+5/D+9.

**Demoable:** two structurally different workflows, one orchestrator, zero
duplicated logic.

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
make verify-deploy MISE_URL=https://<the-link>   # 18 checks against the live instance
```

## If time runs short

Cut in this order, and say so in the README rather than quietly shipping less:

1. **Intake normaliser** (AI feature 2) — nice, not load-bearing.
2. **Document verification assist** (AI feature 3) — same.
3. **Employee onboarding** — one YAML file; cheap to add later, and its absence
   doesn't undermine any claim the project makes. **Cut**, for now: milestone 5
   was taken first because the role is *AI Automation Engineer* and a project
   with no AI in it was the bigger gap. `monthly_report.yaml` demonstrates the
   same "second workflow, same engine, zero branching" property that
   `employee_onboarding.yaml` was there to demonstrate — and it is structurally
   further from client onboarding than an employee flow would have been.
4. **Scheduled reminders** — the collection tracking still works without them.

**Never cut:** idempotency, retry/DLQ, the dashboard's failure view. Those are
the project. A polished happy path with no failure story is the demo this
project was specifically designed not to be.

## Definition of done

- [x] `docker compose up` works from a clean clone with **no credentials and no
      accounts** — including the AI report generator, via the bundled mock model
      (or a real local one with `--profile llm`).
- [x] `make prove-idempotency` passes (14 checks).
- [x] A deliberately failed step is visible, alerted, and replayable from the UI.
- [x] Two workflows — client onboarding and the monthly report — run on the same
      orchestrator with no branching in the engine. (`employee_onboarding.yaml`
      would be a third; it is deferred, not blocked.)
- [x] A report generates; a report with missing metrics refuses to, and says which.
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
      worse than none. Two corrections were made rather than papered over: the
      Anthropic driver ADR-0007 claimed existed was never written, and the
      cached-example fallback it specified was replaced with something honest.
