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

## Milestone 4 — Employee onboarding + documents (~3h)

- `employee_onboarding.yaml` on the same engine. Proves the engine is an engine.
- Document collection: checklist per workflow, upload endpoint, status
  transitions, scheduled reminders at D+2/D+5/D+9.

**Demoable:** two structurally different workflows, one orchestrator, zero
duplicated logic.

## Milestone 5 — AI report generator (~4h)

- `client_metrics` seeded with realistic figures for three demo clients.
- Locked, versioned prompt template.
- `llm` adapter: `ollama` (local default) + `openai_compatible` (Groq hosted),
  with token-budget reservation against the shared `rate_budget` table.
- Deterministic post-generation validation: numeric containment, length bounds,
  banned phrases.
- Review UI with the input metrics shown next to the draft; approve/edit/reject.

**Demoable:** generate a real recap; then delete a metric and watch the generator
refuse to run rather than invent one. The refusal is the better demo.

## Milestone 6 — Ship (~3h)

- README with a 60-second quickstart.
- Deploy to a **Render free web service** with `MOCK_MODE=true` and the `llm`
  adapter on **Groq's free tier**; seed demo data on boot (no persistent disk).
- Cached fallback report so the demo degrades honestly if a free tier throttles.
- Re-verify every free tier in [ADR-0007](adr/0007-open-source-stack.md) before
  sending the link — the table has a shelf life.
- Short screen recording, in case the reviewer doesn't run it.
- ADRs finalised.

## If time runs short

Cut in this order, and say so in the README rather than quietly shipping less:

1. **Intake normaliser** (AI feature 2) — nice, not load-bearing.
2. **Document verification assist** (AI feature 3) — same.
3. **Employee onboarding** — one YAML file; cheap to add later, and its absence
   doesn't undermine any claim the project makes.
4. **Scheduled reminders** — the collection tracking still works without them.

**Never cut:** idempotency, retry/DLQ, the dashboard's failure view. Those are
the project. A polished happy path with no failure story is the demo this
project was specifically designed not to be.

## Definition of done

- [ ] `docker compose up` works from a clean clone with **no credentials and no
      accounts** — including the AI report generator, via local Ollama.
- [ ] `make prove-idempotency` passes.
- [ ] A deliberately failed step is visible, alerted, and replayable from the UI.
- [ ] Both workflows run on the same orchestrator with no branching in the engine.
- [ ] A report generates; a report with missing metrics refuses to.
- [ ] Real credentials in `.env` switch adapters to live APIs without code changes.
- [ ] **Total spend to build, run, and host: $0.** No credit card entered anywhere.
- [ ] Every design doc matches what was actually built. Where it doesn't, the doc
      is updated — a design document that quietly diverges from the system is
      worse than none.
