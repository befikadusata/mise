# ADR-0007 — Zero-cost stack: open source or free tier, no exceptions

**Status:** Accepted · **Date:** 2026-08-03 (revised — LLM exception removed)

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
| **LLM (local)** | **Ollama** | MIT — $0, offline, no account |
| **LLM (hosted)** | **Groq free tier** | $0, no credit card |
| Hosting | Render free web service | $0, no credit card |

## Choosing the hosted LLM provider

One `llm` adapter, one OpenAI-compatible driver, provider selected by env var.
The evaluation:

| Provider | Free limits | No card? | Verdict |
|---|---|---|---|
| **Groq** | **14,400 req/day · 30 RPM · 6,000 TPM** | ✅ | **Chosen** |
| Google AI Studio | 1,500 req/day · 15 RPM · 1M TPM | ✅ | Rejected — see below |
| OpenRouter (`:free`) | 50 req/day · 20 RPM (1,000/day only after a $10 purchase) | ✅ | Fallback only |
| Ollama (local) | Unlimited, offline | n/a | **Local default** |

**Groq wins on the metric that matters for a demo link: durability.** 14,400
requests a day means a hiring manager clicking "Generate report" three months
from now still gets a report. OpenRouter's unfunded 50/day is one enthusiastic
afternoon away from a broken demo, and paying $10 to lift it is exactly the cost
this ADR exists to avoid. Groq's LPU inference is also genuinely fast, which
matters when someone is watching a spinner.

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

Groq's **6,000 tokens/minute** is the real constraint, not the request count. A
report is roughly 1.5K in + 700 out ≈ 2.2K tokens, so about **two reports per
minute**.

Month-end generation for 50 clients therefore cannot fan out — it queues. This
reuses the `rate_budget` table already built for Monday's complexity limits
([03](../03-data-model.md#operations)): the LLM adapter reserves a token budget
before each call and defers when the window is exhausted. One mechanism, two
consumers, which is the payoff for having built rate-budget tracking properly the
first time.

### Configuration

```
LLM_DRIVER=ollama            LLM_MODEL=qwen3:4b        # local default — $0, offline, no account
LLM_DRIVER=openai_compatible LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_DRIVER=openai_compatible LLM_BASE_URL=https://openrouter.ai/api/v1
LLM_DRIVER=anthropic         LLM_MODEL=claude-opus-5   # supported, unused — see below
```

Exact Groq model IDs go in config and are verified at build time; Groq's catalogue
rotates, and hardcoding a model ID into application code is how an integration
breaks quietly six months later.

**Fallback chain** for the hosted demo: configured provider → secondary provider
→ a cached, clearly-labelled example report. A demo that says *"live generation
is rate-limited; showing a saved example"* is honest. One that shows a spinner
forever is not.

### The Anthropic driver stays in the code

It costs about twenty lines and it is not dead weight. RMG's posting names Claude
and OpenAI; if they standardise on either, switching is one environment variable
with no code change. Keeping the driver is what makes that claim true rather than
aspirational.

The cost analysis is also worth recording even though it isn't being spent:
Claude at $5/$25 per MTok works out to **~$0.025 per report**, or about $1.25 a
month across 50 clients. Knowing the number a production migration would cost is
part of the evaluation; paying it to prove a demo works is not.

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

**Bad.** Free tiers do change; the provider table has a shelf life and needs
re-checking before the demo goes out. Groq's 6,000 TPM forces queued rather than
parallel report generation. Open-weight prose is somewhat below frontier quality,
so reviewers will edit slightly more. Ollama pulls a multi-GB model on first run,
which is a slow first experience locally.

**Mitigation.** `docker compose up` defaults to Ollama with a ~2.5 GB model and
prints download progress; `--profile no-ollama` skips it for anyone using a
hosted key. The `edited_text` versus `output_text` distance already tracked in
[03](../03-data-model.md#reporting) measures the prose-quality cost directly, so
if open-weight output turns out to need heavy editing, the dashboard says so
instead of everyone assuming it's fine.

## Hosting note

Fly.io no longer offers a free tier to new signups, and Koyeb closed its free
Starter tier after its early-2026 acquisition. **Render** remains a genuinely free
Docker host with no credit card.

Render free instances have **no persistent disk**, so SQLite is ephemeral there
and the demo reseeds on boot. Stated plainly rather than worked around — a demo
has no data worth surviving a restart. Anything needing durability moves to
Render's free Postgres tier, which the repository layer already accommodates
([ADR-0003](0003-sqlite-and-polling-worker.md)).
