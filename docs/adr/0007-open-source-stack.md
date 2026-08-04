# ADR-0007 — Zero-cost stack: open source or free tier, no exceptions

**Status:** Accepted · **Date:** 2026-08-03 · **Free tiers last verified:
2026-08-04**

> Every limit in this document was re-checked against the providers' own
> published tables on the verification date above, immediately before the demo
> link went out. Two of them had moved since the first draft, and the changes
> are recorded below rather than quietly corrected — a table with a shelf life
> is only useful if you can see how old it is.

## Context

The project must be buildable, runnable, and hostable at **zero cost**. Not
"cheap" — zero. There is no budget for a paid API, so any design that assumes one
is not a design, it's a wish.

That constraint is also good for the work sample itself: an internal tool with no
per-seat licence and no metered dependency is a far easier thing for leadership
to say yes to than one with a monthly invoice attached.

## Decision

Every component is open-source or has a durable free tier with no credit card.
**There is no paid dependency.**

| Component | Choice | Licence / cost |
|---|---|---|
| Runtime | Python 3.12 | PSF, open source |
| Web framework | FastAPI | MIT |
| Database | SQLite | Public domain |
| Containers | Docker Engine / Podman | Apache 2.0 |
| Dashboard | Vanilla HTML/CSS/JS | No dependencies, no build step |
| Notifications | Telegram Bot API | Free, unlimited |
| Provisioning target | Slack Web API | Free (API access isn't gated by paid product tiers) |
| Work management | Monday.com | Free tier: 2 seats, 1,000 API calls/day |
| File storage | Google Drive API | Free with a personal Google account |
| **LLM (offline)** | **Bundled offline drafter** | $0 — no account, no download |
| **LLM (local)** | **Ollama** | MIT — $0, offline, no account |
| **LLM (hosted)** | **Groq free tier** | $0, no credit card |
| Hosting | Render free web service | $0, no credit card |

## Choosing the hosted LLM provider

One `llm` adapter, one OpenAI-compatible driver, provider selected by env var.
The evaluation:

| Provider | Free limits | No card? | Verdict |
|---|---|---|---|
| **Groq** | **30 RPM · up to 14,400 req/day — per model, see below** | ✅ | **Chosen** |
| Google AI Studio | 1,500 req/day · 15 RPM · 1M TPM | ✅ | Rejected — see below |
| OpenRouter (`:free`) | 50 req/day · 20 RPM (1,000/day only after a $10 purchase) | ✅ | Fallback only |
| Ollama (local) | Unlimited, offline | n/a | **Local option** |

**Groq wins on the metric that matters for a demo link: durability.** A hiring
manager clicking "Generate report" three months from now has to get a report.
OpenRouter's unfunded 50/day is one enthusiastic afternoon away from a broken
demo, and paying $10 to lift it is exactly the cost this ADR exists to avoid.
Groq's LPU inference is also genuinely fast, which matters when someone is
watching a spinner.

### Which Groq model, and why the small one

The first draft of this ADR quoted "14,400 req/day · 6,000 TPM" as if it were
one number for the whole provider. It is not — Groq publishes limits **per
model**, and the daily allowance varies by more than an order of magnitude
(verified 2026-08-04):

| Model | RPM | Req/day | Tokens/min | Tokens/day |
|---|---|---|---|---|
| **`llama-3.1-8b-instant`** | 30 | **14,400** | 6,000 | 500,000 |
| `llama-3.3-70b-versatile` | 30 | 1,000 | 12,000 | 100,000 |
| `openai/gpt-oss-120b` | 30 | 1,000 | 8,000 | 200,000 |

**The hosted demo runs the 8B model**, and this is the decision the rest of the
ADR was quietly load-bearing for. The durability argument above only survives
on the model with 14,400 requests a day; the 70B model's 1,000/day is a demo
that works until it doesn't. Choosing the *smallest* model for a feature whose
job is writing client-facing prose would normally be indefensible — the reason
it isn't here is the section that follows, and if that reasoning were wrong,
this choice would be wrong with it.

A report is ~1.5K in + 700 out ≈ 2.2K tokens, so 500,000 tokens/day is roughly
**220 reports a day** against RMG's actual need of a few dozen a month.

**Google AI Studio is rejected despite the better throughput**, because Google's
free tier permits using submitted prompts for model training. The prompts here
contain client business metrics. Even with fabricated demo data, documenting a
default that sends an agency's client performance figures into a training corpus
is the wrong instinct to encode in a system RMG might actually run. Paid Gemini
tiers don't have this term — but paid is off the table, which settles it.

Groq serves **open-weight models only** (Llama, Qwen, gpt-oss class) — no Claude,
GPT, or Gemini. That is fine here, for the reason below.

### Model capability is not the binding constraint

Generating 150 words from eight supplied numbers is constrained writing, not
reasoning. The hard requirement — never state a number nobody supplied — is
enforced by the deterministic numeric-containment check in
[ADR-0005](0005-human-review-gate.md), which is a plain string comparison rather
than a second model grading the first.

That ordering was chosen before this decision and turns out to matter here: the
guardrail's strength is **independent of model quality**, so it grows in relative
importance as the model gets smaller. A 70B open-weight model that occasionally
writes a clumsy sentence is a thirty-second edit for a reviewer. A fabricated
metric is caught mechanically either way.

### Rate limits shape the design

The 8B model's **6,000 tokens/minute** is the real constraint, not the request
count: at ~2.2K tokens a report, that is about **two reports per minute**.

Month-end generation for 50 clients therefore cannot fan out — it queues. This
reuses the `rate_budget` table already built for Monday's complexity limits
([03](../03-data-model.md#operations)): the LLM adapter reserves a token budget
before each call and defers when the window is exhausted. One mechanism, two
consumers, which is the payoff for having built rate-budget tracking properly the
first time.

### Configuration

```
LLM_DRIVER=mock                                        # default — $0, offline, no download
LLM_DRIVER=ollama            LLM_MODEL=qwen3:4b        # a real local model, $0, offline
LLM_DRIVER=openai_compatible LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_DRIVER=openai_compatible LLM_BASE_URL=https://openrouter.ai/api/v1
```

Model IDs live in configuration, never in application code; Groq's catalogue
rotates, and a model ID compiled into an adapter is how an integration breaks
quietly six months later.

**Fallback for the hosted demo:** configured provider → the offline drafter in
`app/drafting.py`, labelled as such on the report and alerted on. A demo that
says *"the provider rate-limited us; this was written from your numbers by a
template"* is honest. One that shows a spinner forever is not.

The fallback is not a canned example, which is what an earlier draft of this
document proposed. A stored example is wrong for a hosted demo in the specific
way that matters: it would show one client's saved paragraph for whichever
client was asked about. The offline drafter writes from *this* request's
metrics, so the numbers stay correct and the output goes through the same
validation as a model's — only the prose degrades. See
[ADR-0008](0008-hosted-demo-shape.md).

### There is no Anthropic driver, and that is a correction

An earlier revision of this ADR claimed a Claude driver was "in the code" and
cost about twenty lines. It was never written, and Anthropic's Messages API is
not OpenAI-shaped, so the existing `openai_compatible` driver does not reach it
either. Recorded here rather than deleted, because a design document that
quietly stops matching the system is worse than no design document.

What *is* true: the seam it would slot into exists and is exercised by three
drivers already ([ADR-0002](0002-adapter-seam.md)), so adding a fourth is a
module and one line in a dispatch table — not an architectural change. RMG's
posting names Claude and OpenAI; if they standardise on either, that is the size
of the job.

The cost analysis is worth recording even though it isn't being spent: Claude at
$5/$25 per MTok works out to **~$0.025 per report**, or about $1.25 a month
across 50 clients. Knowing what a production migration would cost is part of the
evaluation; paying it to prove a demo works is not.

## Telegram for notifications, Slack for provisioning

Different jobs, not competing options for one job.

**Telegram bots cannot create groups, and cannot add users to groups** — users
must join voluntarily. Since "create `#client-{name}` and invite the four
department owners" is a core onboarding step, Telegram cannot replace the Slack
adapter. Doing it anyway would need an MTProto userbot with a real user session
and phone number — a materially worse security story for no gain.

What Telegram *is* better at: reaching a human with zero setup. No OAuth, no
workspace, no app install, no scope review — a token from @BotFather and a chat
ID. That makes it the right transport for operational alerts in a demo a stranger
has to be able to run.

- **Slack adapter** — channel creation, owner invitation, kickoff post. RMG's
  real stack. Runs against the mock server by default; drops in live with a bot
  token plus `channels:manage` and `chat:write`.
- **Telegram adapter** — dead-letter alerts, run failures, report-ready pings,
  document reminders. Live and real in the hosted demo.

The resulting demo property is worth the extra surface: the dashboard shows the
provisioning trail against the mock, **and the reviewer's phone buzzes when a
step dead-letters.** The alerting is genuinely real even though the provisioning
is simulated.

**Routing is configuration.** Alerts go through a `notify` adapter with two
drivers; the Slack adapter already implements `chat.postMessage` for the kickoff,
so the Slack notify driver is nearly free:

```
NOTIFY_DRIVER=telegram                              # default — no workspace needed
NOTIFY_DRIVER=slack     NOTIFY_TARGET=#ops-alerts
```

If RMG would rather keep internal notifications in Slack, that is one line.

## Consequences

**Good.** Clone-to-running requires no account, no card, and no network. The
zero-cost path is the complete feature set, not a degraded one. Nothing here can
have a free tier withdrawn in a way that breaks the repository — the only hosted
dependency is swappable by environment variable, with a documented fallback
chain.

**Bad.** Free tiers do change; the provider table has a shelf life, which is why
it now carries a verification date and why re-checking it is a step in
[07](../07-build-plan.md). Two of its numbers had already moved between the
first draft and that check. The 6,000 TPM ceiling forces queued rather than
parallel report generation. Open-weight prose from an 8B model is well below
frontier quality, so reviewers will edit more.

**Mitigation.** The `edited_text` versus `output_text` distance already tracked
in [03](../03-data-model.md#reporting) measures the prose-quality cost directly:
if the 8B model turns out to need heavy editing, the dashboard says so instead
of everyone assuming it's fine, and the model ID is one environment variable.
The default driver is the bundled offline drafter rather than Ollama, so nothing
downloads a multi-GB model just to run `docker compose up`
([07](../07-build-plan.md#milestone-5--ai-report-generator-4h--built)).

## Hosting note

Fly.io no longer offers a free tier to new signups, and Koyeb closed its free
Starter tier after its early-2026 acquisition. **Render** remains a genuinely
free Docker host with no credit card — re-verified 2026-08-04: 512 MB RAM,
0.1 CPU, 750 instance-hours a month, Docker and Blueprint (`render.yaml`)
supported on the free plan.

Two free-plan properties the deployment is built around rather than fighting,
both confirmed on the same date:

- **No persistent disk.** SQLite is ephemeral there, so the demo reseeds on
  boot. Stated plainly rather than worked around — a demo has no data worth
  surviving a restart. Anything needing durability moves to Render's free
  Postgres tier, which the repository layer already accommodates
  ([ADR-0003](0003-sqlite-and-polling-worker.md)).
- **Spins down after 15 minutes idle**, with a 30–60s cold start on the next
  request. Documented next to the link, because an unexplained minute of
  nothing reads as "broken" rather than "asleep".

The shape that follows from "one free web service" — mock vendors embedded in
the app process instead of a second container — is
[ADR-0008](0008-hosted-demo-shape.md).
