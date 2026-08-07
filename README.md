# Mise — Onboarding & Reporting Automation

[![CI](https://github.com/befikadusata/mise/actions/workflows/ci.yml/badge.svg)](https://github.com/befikadusata/mise/actions/workflows/ci.yml)

> *Mise en place* — everything in its place before service starts.

Mise runs the two workflows a hospitality marketing agency repeats most —
**onboarding a new client** and **onboarding a new employee** — plus the
**monthly performance report** every account manager writes by hand. A webhook
arrives, a durable run is created, steps execute against real HTTP APIs,
failures retry with backoff, and anything that exhausts its retries lands in a
dead-letter queue with an alert and a one-click replay.

Built as a work sample for Restaurant Media Group's *Technical Systems & AI
Automation Engineer* role.

![The Mise dashboard: run list, health tiles, Monday's API budget, and three open dead letters](docs/images/dashboard.png)

## The interesting part is the failure path

Anyone can wire a form to Monday.com on the happy path. This repo exists for what
happens when step 4 of 12 returns a 500 and the webhook redelivers:

- Monday's `create_item` has **no idempotency guarantee** — a naive retry creates
  duplicate tasks on a client board.
- Monday and Slack both report failures as **HTTP 200** — a GraphQL `errors`
  array and `{"ok": false}` respectively. Checking status codes alone records
  every one of those as a success.
- Monday enforces **two independent limits** (complexity points/min and
  calls/day) and tells you how long to wait in `retry_in_seconds`. Mise honours
  that number rather than its own curve, and holds steps back *before* the call
  on both dimensions.
- Google Drive **service accounts have no storage quota**, so the obvious
  "create the client folder" implementation fails in production with
  `storageQuotaExceeded` — and the usual fix, a Shared Drive, needs a paid
  Workspace plan. Mise defaults to user OAuth credentials instead.

Those facts shaped more of this design than the happy path did — see
[04 — Integrations](docs/04-integrations.md) and
[05 — Reliability](docs/05-reliability.md).

![A failed step expanded: a Monday GraphQL error arriving as HTTP 200, classified terminal, with the exact request and response that caused it](docs/images/run-timeline.png)

That is the second bullet, on screen: HTTP 200, classified `terminal`, with the
request and response stored per attempt. Credentials are redacted on write,
before the row is inserted — not on render.

## Running it

No credentials. No accounts. No network access required.

```bash
docker compose up -d          # two containers: the app and the mock vendor APIs
make demo                     # sign and POST an intake webhook
open http://localhost:8080    # watch it settle in the dashboard
```

A client who bought 3 of the 12 service lines produces **21 step rows: 9 that run
now, 9 recorded as `skipped`, and 3 document reminders on the calendar** —
because "why was there no Google Ads task?" should be answerable from the run
itself, not from someone's memory. The timeline shows each skipped step with the
`when:` condition that skipped it.

```bash
make demo-employee     # the second workflow, same engine: a new hire
make demo-contractor   # the same hire as a contractor: 3 steps skip, W-9 replaces I-9/W-4
make documents         # the D+2/D+5/D+9 chase, one second to the day locally
make demo-verify       # a signed form, an unsigned one, and a scan we can't read
make demo-failure      # break Monday permanently: dead letters, an alert, a replay
make demo-form         # a real Typeform payload, signed Typeform's way
```

Without Docker, for the tests and linter:

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
make check                    # ruff + 224 tests, exactly what CI runs
```

## The form is where the run comes from

`make demo` posts the canonical payload. Real clients fill in a Typeform, which
sends something else entirely: nested answers keyed by field ID, signed with
base64 rather than hex, and options carrying the prose a respondent *saw*.
`POST /forms/{provider}/{workflow}` is that hop, and it is a route here rather
than the Make or n8n scenario the design originally assumed
([ADR-0010](docs/adr/0010-form-intake-bridge.md)).

The failure it exists to prevent is a quiet one. A client ticks
`"Social Media Management"`; the workflow's `when:` tests
`'social_media_management' in services`. Miss the translation and every service
task evaluates false — the board is created, not one task is on it, and nothing
anywhere is red.

```bash
make demo-form-unmapped   # tick a service nobody mapped
```

That returns a **400 naming the option**, and creates no run. Accepting it and
dropping the value would mean a client who bought a service that no one was ever
assigned — so the mapping in [`config/form_mappings.yaml`](config/form_mappings.yaml)
is validated at boot, and an option it does not recognise is refused rather than
discarded.

## Prove the reliability claims rather than taking them on faith

```bash
make prove-idempotency        # 15 checks, four routes to a duplicate, zero duplicates
```

```
1. Concurrent redelivery + a vendor that fails and recovers
  [PASS] 5 identical deliveries create exactly 1 run          1 accepted, 4 duplicate
  [PASS] the injected failure was retried and recovered       task_social on attempt 2
2. Worker killed mid-run, then restarted
  [PASS] steps were genuinely in flight when the process died drive_folder, monday_board, …
  [PASS] every in-flight step was reclaimed after the restart
  [PASS] existing objects were found and adopted, not recreated       6 step(s)
3. Operator replays the entire run from scratch
  [PASS] replaying every step created nothing new
  [PASS] creates completed from the ledger without a vendor call      6 step(s)
4. What the vendors actually hold
  [PASS] exactly 1 Monday board / 1 Slack channel / 6 Drive folders / 3 items
```

Step 2 is a real `kill -9` with vendor calls open, and it submits a *new* run
rather than replaying the old one — a replay would short-circuit on the ledger
and make no calls at all, so there would be nothing in flight to interrupt and
nothing proved.

Two mechanisms carry that, and the second is the one that matters: an
idempotency ledger keyed on `(run_id, step_key, inputs)`, which protects a run
from itself, and **search-before-create against each object's natural key**,
which is what protects one run from another. The ledger is consulted in the
worker rather than in the adapters, so an adapter author cannot forget it. The
searches paginate, because a natural-key scan that stops at the first page
reports "does not exist" for anything past it and creates the duplicate it was
guarding against; when a search cannot be finished, the step fails to the
dead-letter queue rather than creating something that may already exist.

**CI runs that same proof on every push**, against a real Docker stack with no
credentials — not just the unit tests. A reliability claim is worth what the last
run of it proved, and the failure mode this project exists to prevent is exactly
the one that stays green in a test suite while the real thing regressed.

## The AI feature, and the reason it is safe

The monthly recap runs as a **workflow on the same orchestrator** — three steps,
deterministic gate → model → deterministic check — so it inherits retry,
dead-lettering, alerting and replay without a line of code written for any of
them.

```bash
make report                  # a recap generated from validated metrics
make report-blocked          # a required metric is missing → it refuses to write one
make report-hallucination    # the model invents a number → the check catches it
```

The second is the better demo: the model is never called, because a recap with a
hole in it is worse than no recap and a model asked to write around a missing
number will fill it. The third shows why the guardrail is arithmetic — every
number in the draft must be one of the numbers that went in, so **its strength
does not depend on model quality**. That is what makes `$0` of LLM spend an
engineering decision rather than a compromise, and it is why the hosted demo can
fall back to a bundled offline drafter when the free tier runs out, label the
report `offline_drafter`, alert, and still pass the same check.

A second assist triages each uploaded document — is this plausibly the form we
asked for, is it signed, what year is on it — and **cannot verify one**: the
module makes a single write and that write touches one column, so `verified_by`
holds a person's name or nothing at all. [06 — AI features](docs/06-ai-features.md)
covers both, their guardrails, and the third feature that was designed and
deliberately not built.

## The five pages

| | |
|---|---|
| `/` | Run list, health tiles, Monday's API budget, open dead letters |
| `/runs/{id}` | Step timeline, and the exact request and response of every vendor call |
| `/onboarding/{id}` | What the client sees: progress, outstanding documents, a form to send them |
| `/reports` · `/reports/{id}` | Every recap, what validation made of it, and the numbers it was given |

Server-rendered, no build step. Retry and replay are ordinary form posts, so they
work with JavaScript disabled — a button that only exists in JS is missing
exactly when you need it. **There is no authentication on any of them**: single
agency, trusted internal users, and a shared secret on the webhook. That is a
deliberate scope cut with a stated consequence, not an oversight
([01 — Problem & scope](docs/01-problem-and-scope.md#explicitly-out-of-scope)).

## The live demo

> **Deploy it yourself in two minutes:** Render → New → Blueprint → point at this
> repo. [`render.yaml`](render.yaml) describes the whole thing, the free plan
> needs no credit card, and every value has a working default — an `LLM_API_KEY`
> is optional, not required.

Two things look like bugs and are not: **the first request takes 30–60 seconds**
(a free instance sleeps after fifteen minutes), and **data resets on every wake**
(no persistent disk, so demo metrics are rebuilt relative to today). Every
command above works against the deployment, because the mock vendor APIs are
served from its own `/mock-api` mount rather than a second container
([ADR-0008](docs/adr/0008-hosted-demo-shape.md)):

```bash
export MISE_URL=https://<the-link>
export MOCK_URL=$MISE_URL/mock-api

make verify-deploy      # 27 checks against the live instance, before you send the link
```

## Status and design

**All six milestones built and running.** The design docs were written first on
purpose — the role weights "excellent documentation" and "ability to simplify
complex processes," and the build plan is the artifact that proves the thinking
happened before the typing. Milestone 4 was cut first and built last;
[why that order](docs/07-build-plan.md#if-time-runs-short) is the scope-discipline
story.

| Document | What it covers |
|---|---|
| [01 — Problem & scope](docs/01-problem-and-scope.md) | What's automated, what's deliberately out of scope, how success is measured |
| [02 — Architecture](docs/02-architecture.md) | Components, request lifecycle, workflow format, deployment shape |
| [03 — Data model](docs/03-data-model.md) | Runs, steps, attempts, remote refs, documents, metrics |
| [04 — Integrations](docs/04-integrations.md) | Per-platform API reality: auth, scopes, limits, and the gotchas above |
| [05 — Reliability](docs/05-reliability.md) | Idempotency, retry policy, DLQ, monitoring, replay |
| [06 — AI features](docs/06-ai-features.md) | The two AI features, their guardrails, and the one not built |
| [07 — Build plan](docs/07-build-plan.md) | Milestones, scope cuts, and what "done" means |
| [08 — Demo script](docs/08-demo-script.md) | A seven-minute walkthrough, failure path first |
| [ADRs](docs/adr/) | The nine decisions worth writing down, downsides included |

**There is no paid dependency anywhere in this project** — Python · FastAPI ·
SQLite · Jinja, Telegram for alerts, and an LLM that is a bundled offline drafter
by default, Ollama locally, or Groq's free tier when hosted. Every free tier in
[ADR-0007](docs/adr/0007-open-source-stack.md) was re-verified against the
providers' own tables on **2026-08-04**, and the ADR carries that date — a
free-tier table without one is a table nobody can trust.

Three things I'd want to confirm rather than assume — the Monday board template
and column IDs, whether monthly metrics live in a sheet the team already
maintains, and the tolerance for AI-drafted client-facing copy — are open
questions with the reasoning behind them in
[01 — Problem & scope](docs/01-problem-and-scope.md#open-questions).

## Licence

[MIT](LICENSE). Written as a work sample; reuse any of it.
