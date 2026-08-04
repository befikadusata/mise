# Mise — Onboarding & Reporting Automation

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

**Design complete. Milestones 1–2 of 6 built and running.** The design docs were
written first on purpose — the role explicitly weights "excellent documentation"
and "ability to simplify complex processes," and the build plan is the artifact
that proves the thinking happened before the typing.

| Milestone | State |
|---|---|
| 1 — Skeleton: intake → durable run → worker → adapters → mock vendors | **Done.** A signed webhook settles 18 materialised steps in ~1s |
| 2 — Reliability: ledger, search-before-create, backoff, DLQ, alerts | **Done.** `make prove-idempotency` passes 14 checks |
| 3 — Dashboard: run timeline, attempt inspector, retry/replay, client tracker | **Done.** Three pages, no build step |
| 4 — Employee onboarding + document collection | Next |
| 5 — AI report generator | — |
| 6 — Ship: hosted demo | — |

What runs today: HMAC-verified intake with run-level dedupe, workflow YAML
compiled to a validated step DAG, a concurrent polling worker, live adapters for
Monday (GraphQL), Slack, and Drive against a mock server that injects failures on
demand, a per-attempt audit trail with secret redaction, an idempotency ledger
with search-before-create, classification-driven retry with jittered backoff, a
dead-letter queue with alerting and one-call replay, rate-budget accounting
against Monday's published limits, an operator dashboard with a per-attempt
request/response inspector, a client-facing progress tracker, and 110 tests.

| Document | What it covers |
|---|---|
| [01 — Problem & scope](docs/01-problem-and-scope.md) | What's actually being automated, what's deliberately out of scope, how success is measured |
| [02 — Architecture](docs/02-architecture.md) | Components, request lifecycle, workflow definition format, deployment shape |
| [03 — Data model](docs/03-data-model.md) | Schema for runs, steps, attempts, remote refs, documents, metrics |
| [04 — Integrations](docs/04-integrations.md) | Per-platform API reality: auth, scopes, limits, and the gotchas above |
| [05 — Reliability](docs/05-reliability.md) | Idempotency, retry policy, DLQ, monitoring, replay |
| [06 — AI features](docs/06-ai-features.md) | The report generator and intake normaliser, with guardrails |
| [07 — Build plan](docs/07-build-plan.md) | Milestones, scope cuts, and what "done" means |
| [ADRs](docs/adr/) | The seven decisions worth writing down, downsides included |

## Running it

No credentials. No accounts. No network access required.

```bash
docker compose up -d          # two containers: the app and the mock vendor APIs
make demo                     # sign and POST an intake webhook
open http://localhost:8080    # watch it settle in the dashboard
```

A client who bought 3 of the 12 service lines produces **18 step rows: 9 that
run and 9 recorded as `skipped`** — because "why was there no Google Ads task?"
should be answerable from the run itself, not from someone's memory. The
timeline shows the skipped ones with the `when:` condition that skipped them.

Three pages, all server-rendered, no build step:

| | |
|---|---|
| `/` | Run list, health tiles, Monday's API budget, open dead letters |
| `/runs/{id}` | Step timeline, and **the exact request and response of every vendor call** — credentials already redacted, because they were redacted before the row was written |
| `/onboarding/{id}` | What the client sees: plain-language progress and the documents still outstanding |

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

Every provisioning adapter points at a bundled mock API server that speaks the
real request/response shapes — including Monday returning errors as HTTP 200.
Set real credentials in `.env` and the same code talks to the real Monday.com,
Slack, and Google Drive; the switch is the base URL, not a second
implementation ([ADR-0002](docs/adr/0002-adapter-seam.md)).

Two optional extras, both free:

```bash
TELEGRAM_BOT_TOKEN=...              # real alerts on your phone; make telegram-chat-id
docker compose --profile llm up     # add local Ollama for the report generator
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
| **LLM** | **Ollama** locally · **Groq free tier** hosted | **$0**, no card |
| Hosting | Render free web service | Free, no card |

**There is no paid dependency anywhere in this project.** `docker compose up`
runs the complete system — including the AI report generator, via a local Ollama
model — with no account, no API key, and no network access. The hosted demo uses
Groq's free tier (14,400 req/day, no credit card). See
[ADR-0007](docs/adr/0007-open-source-stack.md) for the full licence audit and the
provider evaluation.

The `llm` adapter is provider-agnostic by design: Ollama, any OpenAI-compatible
endpoint, or Claude, selected by one environment variable. If RMG standardises on
a specific provider, that's a config change, not a code change.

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
