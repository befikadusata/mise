# Mise — Onboarding & Reporting Automation

[![CI](https://github.com/befikadusata/mise/actions/workflows/ci.yml/badge.svg)](https://github.com/befikadusata/mise/actions/workflows/ci.yml)

> *Mise en place* — everything in its place before service starts.

Mise is a small orchestration service that runs the two workflows a hospitality
marketing agency repeats most: **onboarding a new client** and **onboarding a new
employee** — plus the **monthly performance report** that every account manager
writes by hand.

It is built as a work sample for Restaurant Media Group's *Technical Systems & AI
Automation Engineer* role. It is a real, runnable system, not a slideware demo:
a webhook comes in, a durable run is created, steps execute against real HTTP
APIs, failures retry with backoff, and anything that exhausts its retries lands
in a dead-letter queue with an alert and a one-click replay.

## The interesting part is the failure path

Anyone can wire a form to Monday.com on the happy path. The reason this repo
exists is what happens when step 4 of 9 returns a 500 and the webhook redelivers:

- Monday's `create_item` has **no idempotency guarantee** — a naive retry
  creates duplicate tasks on a client board. Mise makes every mutating step
  idempotent at the application level ([design](docs/05-reliability.md)).
- Monday enforces **two independent limits** (complexity points/min and calls/day)
  and tells you how long to wait in `retry_in_seconds`. Mise honours it.
- Google Drive **service accounts have no storage quota**, so the obvious
  "create the client folder" implementation fails in production with
  `storageQuotaExceeded` — and the usual fix, a Shared Drive, needs a paid
  Workspace plan. Mise defaults to user OAuth credentials instead
  ([why](docs/04-integrations.md#google-drive)).
- Monday and Slack both report failures as **HTTP 200** — a GraphQL `errors`
  array and `{"ok": false}` respectively. Checking status codes alone records
  every one of those as a success.

Those facts shaped more of this design than the happy path did.

## Status

**All six milestones built and running.** The design docs were written
first on purpose — the role explicitly weights "excellent documentation" and
"ability to simplify complex processes," and the build plan is the artifact that
proves the thinking happened before the typing.

| Milestone | State |
|---|---|
| 1 — Skeleton: intake → durable run → worker → adapters → mock vendors | **Done.** A signed webhook settles 21 materialised steps in ~1s |
| 2 — Reliability: ledger, search-before-create, backoff, DLQ, alerts | **Done.** `make prove-idempotency` passes 14 checks |
| 3 — Dashboard: run timeline, attempt inspector, retry/replay, client tracker | **Done.** Five pages, no build step |
| 5 — AI report generator: locked prompt, refusal gate, validation, review UI | **Done.** A second workflow on the same engine |
| 6 — Ship: one-container hosted demo, honest degradation, verifier | **Done.** `make verify-deploy` checks 27 claims against the live link |
| 4 — Employee onboarding + document collection | **Done, last.** Cut first, built after the rest — [why that order](docs/07-build-plan.md#if-time-runs-short). The third workflow needed no code |

What runs today: HMAC-verified intake with run-level dedupe, workflow YAML
compiled to a validated step DAG, a concurrent polling worker, live adapters for
Monday (GraphQL), Slack, and Drive against a mock server that injects failures on
demand, a per-attempt audit trail with secret redaction, an idempotency ledger
with search-before-create, classification-driven retry with jittered backoff, a
dead-letter queue with alerting and one-call replay, rate-budget accounting
against Monday's published limits and the LLM's token window, an operator
dashboard with a per-attempt request/response inspector, a client-facing progress
tracker, document collection with uploads that land in Drive and a D+2/D+5/D+9
chase that runs as scheduled steps, an AI report generator that refuses to invent
numbers and degrades visibly when its provider is out, an AI verification assist
that triages each upload without being able to sign one off, and 196 tests.

## The live demo

> **Deploy it yourself in two minutes:** Render → New → Blueprint → point at this
> repo. [`render.yaml`](render.yaml) describes the whole thing, the free plan
> needs no credit card, and every value has a working default — an `LLM_API_KEY`
> is optional, not required.

Two things worth knowing before clicking a hosted link, because both look like
bugs and neither is:

- **The first request takes 30–60 seconds.** A free Render instance sleeps after
  fifteen minutes idle. Subsequent pages are immediate.
- **Data resets.** Free instances have no persistent disk, so the database is
  rebuilt on every wake — three demo clients' metrics for *last month*, computed
  from today rather than frozen in the repo. Anything you generate is real while
  you're there and gone by tomorrow.

Every command in this README works against the deployment, because the mock
vendor APIs are served from its own `/mock-api` mount rather than a second
container ([ADR-0008](docs/adr/0008-hosted-demo-shape.md)):

```bash
export MISE_URL=https://<the-link>
export MOCK_URL=$MISE_URL/mock-api

make verify-deploy      # 27 checks against the live instance
make report-blocked     # yes, the refusal demo runs against the hosted link too
```

There is a [seven-minute walkthrough script](docs/08-demo-script.md) if you would
rather read the tour than take it.

| Document | What it covers |
|---|---|
| [01 — Problem & scope](docs/01-problem-and-scope.md) | What's actually being automated, what's deliberately out of scope, how success is measured |
| [02 — Architecture](docs/02-architecture.md) | Components, request lifecycle, workflow definition format, deployment shape |
| [03 — Data model](docs/03-data-model.md) | Schema for runs, steps, attempts, remote refs, documents, metrics |
| [04 — Integrations](docs/04-integrations.md) | Per-platform API reality: auth, scopes, limits, and the gotchas above |
| [05 — Reliability](docs/05-reliability.md) | Idempotency, retry policy, DLQ, monitoring, replay |
| [06 — AI features](docs/06-ai-features.md) | The report generator and the verification assist, their guardrails, and the third feature that was designed and deliberately not built |
| [07 — Build plan](docs/07-build-plan.md) | Milestones, scope cuts, and what "done" means |
| [08 — Demo script](docs/08-demo-script.md) | A seven-minute walkthrough, failure path first |
| [ADRs](docs/adr/) | The nine decisions worth writing down, downsides included |

## Running it

No credentials. No accounts. No network access required.

```bash
docker compose up -d          # two containers: the app and the mock vendor APIs
make demo                     # sign and POST an intake webhook
open http://localhost:8080    # watch it settle in the dashboard
```

A client who bought 3 of the 12 service lines produces **21 step rows: 9 that
run now, 9 recorded as `skipped`, and 3 document reminders on the calendar** —
because "why was there no Google Ads task?" should be answerable from the run
itself, not from someone's memory. The timeline shows the skipped ones with the
`when:` condition that skipped them.

The same engine onboards a new hire, from a YAML file that needed no code:

```bash
make demo-employee     # Workspace account, equipment, payroll, paperwork
make demo-contractor   # the same hire as a contractor: 3 steps skip, and the
                       # checklist swaps the I-9 and W-4 for a W-9
```

Documents are collected, not just listed. The client uploads from their tracker,
the file goes to their Drive folder (Mise keeps the reference, never the bytes),
a person verifies it or sends it back with a reason, and reminders go out at
D+2/D+5/D+9 — as ordinary workflow steps, so they retry, alert and replay like
everything else ([ADR-0009](docs/adr/0009-documents-and-scheduled-steps.md)). A
reminder checks what is still outstanding *when it runs*, so a client who sent
everything on day one is never chased — and the run records that they weren't.
Locally a day is worth a second, so the whole nine-day sequence plays out while
you watch:

```bash
make documents         # outstanding · received · verified · sent back
```

**An AI assist triages each upload as it arrives** — is this plausibly the form
we asked for, is it signed, what year is on it — and writes a hint under the
document on the run page. It cannot verify anything: the module makes one write
and that write touches one column, so `verified_by` still holds a person's name
or nothing at all. It runs after the client's upload has already been confirmed,
so a slow model never becomes a restaurant owner watching a spinner, and its
answer goes through a deterministic guard that drops unknown keys, collapses
values outside the allowed set, and withholds any sentence claiming a sign-off —
showing the reviewer that it did.

```bash
make demo-verify       # a signed form, an unsigned one, and a scan we can't read
```

The hint differs across all three. The status does not: every one lands in
`received`, waiting for a person. There is no offline fallback here, unlike the
report generator, and [that is deliberate](docs/06-ai-features.md#no-offline-fallback-deliberately)
— nothing can tell you whether a W-4 is signed without looking at it, so a dead
provider produces "no automated check ran" rather than a guess wearing the same
UI.

Five pages, all server-rendered, no build step:

| | |
|---|---|
| `/` | Run list, health tiles, Monday's API budget, open dead letters |
| `/runs/{id}` | Step timeline, and **the exact request and response of every vendor call** — credentials already redacted, because they were redacted before the row was written |
| `/onboarding/{id}` | What the client sees: plain-language progress, the documents still outstanding, and a plain form to send them |
| `/reports` | Every monthly recap and what validation made of it |
| `/reports/{id}` | The review screen: the draft, and the exact numbers it was given, side by side |

Retry and replay are ordinary form posts, so they work with JavaScript
disabled — a button that only exists in JS is missing exactly when you need it.

Prove the reliability claims rather than taking them on faith:

```bash
make prove-idempotency
```

Four separate routes to a duplicate client board, and none of them produces one:

```
1. Concurrent redelivery + a vendor that fails and recovers
  [PASS] 5 identical deliveries create exactly 1 run          1 accepted, 4 duplicate
  [PASS] the injected failure was retried and recovered       task_social on attempt 2
2. Worker killed mid-run, then restarted
  [PASS] steps were genuinely in flight when the process died task_social, task_gbp, …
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

**CI runs that same proof on every push**, against a real Docker stack with no
credentials — not just the unit tests. A reliability claim is worth what the last
run of it proved, and the failure mode this project exists to prevent is exactly
the one that stays green in a test suite while the real thing regressed. The
workflow is [`.github/workflows/ci.yml`](.github/workflows/ci.yml); `make check`
runs the lint-and-tests half locally.

Break something permanently and watch it dead-letter:

```bash
make demo-failure             # Monday rejects every create_item, forever
make dlq                      # 3 open dead letters, each with the exact request
                              # and response that caused it — and an alert fired
make metrics                  # dead_letters_open, steps_retrying, rate budget
```

Then fix the vendor and replay from where it broke — the **Replay failed**
button on the run page, or:

```bash
make reset
curl -XPOST localhost:8080/api/runs/<run_id>/replay    # only the failed steps rerun
```

The run page also has **Replay all**, which resets even the successful steps and
re-runs the entire workflow. It is safe for the same reason `make
prove-idempotency` passes: every create short-circuits on its ledger entry, and
the timeline shows each one as *"idempotency ledger hit — no vendor call made"*
rather than silently completing.

## The AI feature, and the reason it is safe

The monthly performance recap every account manager writes by hand. It runs as a
**workflow on the same orchestrator** — three steps, deterministic gate → model →
deterministic check — so it inherits retry, dead-lettering, alerting and replay
without a line of code written for any of them.

```bash
make report                  # a recap generated from validated metrics
make report-blocked          # a required metric is missing → it refuses to write one
make report-hallucination    # the model invents a number → the check catches it
```

The second command is the better demo:

```
failed     metrics_gate  cannot generate report — missing metric(s): email_open_rate;
                         not yet validated by a human: website_sessions
pending    draft
pending    review_gate

No report was produced — the run stopped at the metrics gate.
```

The model was never called. A recap with a hole in it is worse than no recap, and
a model asked to write around a missing number will fill it. The refusal
dead-letters like any other terminal failure, so it alerts, carries the missing
names, and replays the moment the number lands.

The third shows why the guardrail is arithmetic rather than a second model:

```
Report flagged — FLAGGED
  ! unsupported_number: "18" does not appear in the supplied metrics
    "Compared to the industry average, this puts you roughly 18% ahead of
     similar restaurants in your area."
  ! banned_phrase: "industry average" claims something we cannot source
```

Every number in the draft must be one of the numbers that went in — a plain
containment check, so **its strength does not depend on model quality**. That is
what makes "$0 of LLM spend" an engineering decision rather than a compromise: a
small model that writes clumsy prose is a style problem a reviewer fixes in
thirty seconds, and a fabricated metric is caught mechanically either way. A
flagged draft is stored, not discarded — a silent regeneration loop would hide
precisely the failure this exists to surface.

Three drivers, `$0` on all three: the **bundled offline drafter** by default (no
account, no key, no download), a real local model via `--profile llm` with
Ollama, or **Groq's free tier** for the hosted demo. The offline drafter and Groq
speak the same protocol, so the demo runs the hosted code path. To be exact about
what the drafter is: a template filler that reads the metric block out of the
prompt and writes those numbers back — it exists so the pipeline is runnable
offline and so the guardrail can be triggered on cue, not to stand in for a
language model.

**And when the free tier runs out, it says so.** A quota that is exhausted, a key
that expired, or a rate limit with a long window all produce a report drafted by
that same offline drafter — labelled `offline_drafter` on the review page, with
an operator alert, and passing the same numeric containment check. It writes from
*this* client's metrics rather than replaying a saved example, which is the
difference between degrading and lying. The hosted demo therefore cannot be
broken by a quota; at worst the prose gets flatter and the page tells you why
([ADR-0008](docs/adr/0008-hosted-demo-shape.md)).

Every provisioning adapter points at a bundled mock API server that speaks the
real request/response shapes — including Monday returning errors as HTTP 200.
Set real credentials in `.env` and the same code talks to the real Monday.com,
Slack, and Google Drive; the switch is the base URL, not a second
implementation ([ADR-0002](docs/adr/0002-adapter-seam.md)).

Two optional extras, both free:

```bash
TELEGRAM_BOT_TOKEN=...              # real alerts on your phone; make telegram-chat-id

# Swap the mock model for a real one running on your machine:
docker compose --profile llm up
docker compose exec ollama ollama pull qwen3:4b
LLM_DRIVER=ollama docker compose up -d app
```

## Stack — open source or free, end to end

| Layer | Choice | Cost |
|---|---|---|
| Runtime / web | Python 3.12 · FastAPI | Open source |
| Database | SQLite | Public domain |
| Containers | Docker Engine / Podman | Apache 2.0 |
| Dashboard | Jinja templates + one stylesheet — no framework, no build step | — |
| **Alerting** | **Telegram Bot API** | Free, unlimited |
| Provisioning | Slack · Monday.com · Google Drive | Free tiers |
| **LLM** | **Bundled offline drafter** by default · **Ollama** locally · **Groq free tier** hosted | **$0**, no card |
| Hosting | Render free web service | Free, no card |

**There is no paid dependency anywhere in this project.** `docker compose up`
runs the complete system — including the AI report generator — with no account,
no API key, and no network access. The hosted demo uses Groq's free tier on
`llama-3.1-8b-instant`: 14,400 requests a day, no credit card. Every free tier in
[ADR-0007](docs/adr/0007-open-source-stack.md) was re-verified against the
providers' own tables on **2026-08-04**, and the ADR carries that date — a
free-tier table without one is a table nobody can trust.

Picking the *smallest* model for a writing feature is the kind of decision that
needs a reason. It has one: Groq publishes limits per model, and the 8B model's
14,400 requests a day against the 70B model's 1,000 is the difference between a
link that works in three months and one that doesn't. That trade is only
available because the safety check is arithmetic rather than model judgement — a
clumsy sentence is a thirty-second edit, and a fabricated metric is caught either
way.

The `llm` adapter is provider-agnostic by design: the offline drafter, Ollama, or
any OpenAI-compatible endpoint, selected by one environment variable. Claude and
OpenAI's own APIs would each need a driver module — about twenty lines against
the existing seam, not an architectural change — and ADR-0007 records what that
would cost to run.

### Telegram for alerts, Slack for provisioning

Not a compromise — different jobs. **A Telegram bot cannot create a group or add
users to one**, so it can't replace the Slack channel-provisioning step. What it
can do is reach a human with sixty seconds of setup and no OAuth, which makes it
the right transport for operational alerts.

The result: in the demo, provisioning runs against the mock server *and your
phone actually buzzes when a step dead-letters.* The alerting is real even though
the provisioning is simulated.

## Open questions for RMG

Things I'd want to confirm rather than assume — see
[01 — Problem & scope](docs/01-problem-and-scope.md#open-questions) for the full list:

1. Which Monday.com board template and column IDs client tasks should map to.
2. Whether monthly metrics live in a sheet the team already maintains, or should
   be pulled live per-platform (GBP's approval gate makes this a real decision).
3. Tolerance for AI-drafted client-facing copy: auto-send, or account-manager
   review gate before it leaves the building.

## Licence

[MIT](LICENSE). Written as a work sample; reuse any of it.
