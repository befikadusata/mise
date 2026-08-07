# 06 — AI Features

Three AI surfaces, ordered by how much time they save per unit of risk they add.
All three run **server-side** through one pluggable `llm` adapter — Ollama
locally, Groq's free tier when hosted, both at zero cost
([ADR-0007](adr/0007-open-source-stack.md)). None of them can send anything to a
client, or sign anything off, without a human clicking approve.

| # | Feature | Saves | Risk | Priority | Built |
|---|---|---|---|---|---|
| 1 | Monthly performance report | ~45 min × clients × 12/yr | Client-facing copy | P0 | yes |
| 2 | Intake normaliser | ~10 min per new client | Internal only | P1 | no — designed below |
| 3 | Document verification assist | ~5 min per document | Internal, advisory | P2 | yes |

Two are running code; the normaliser is a design. It is the one thing on the
[cut list](07-build-plan.md#if-time-runs-short) that stayed cut, and the section
on it says so rather than describing it as though it exists.

---

## 1. Monthly performance report

### The rule that makes it safe

**The model never sees a number a human hasn't validated, and never sees a tool
it could use to find one.** It receives a closed set of metrics as text and is
instructed to write about exactly those. If a required metric is missing, the
generator refuses to run and flags the gap — it does not produce a report with a
hole in it, and it certainly does not fill the hole.

This is the difference between "AI writes our client reports" being a
productivity win and being a liability. An invented 12% engagement lift in a
recap sent to a restaurant owner is not a bug you get to fix quietly.

### Pipeline

**Built as a workflow on the same orchestrator**, not as a special case in the
engine — `workflows/monthly_report.yaml`, three steps, same intake path:

```
POST /api/reports {client_id, period}      # or the 1st-of-month scheduler
  │
  ├─ metrics_gate   (reports.load_metrics)  deterministic
  │    ├─ Load client_metrics for (client, period)
  │    ├─ Assert every required metric present AND validated_by IS NOT NULL
  │    └─ else → report status=blocked, dead letter with the missing list, alert
  │
  ├─ draft          (llm.generate)          the only non-deterministic step
  │    ├─ Render locked prompt template (versioned, stored with the output)
  │    ├─ Token budget reserved before the call (Groq: 6,000 TPM) — queue, don't fan out
  │    └─ mock (bundled) | ollama (local) | openai_compatible (Groq free tier)
  │
  └─ review_gate    (reports.store_draft)   deterministic
       ├─ Numeric containment, shape, banned phrases (app/validation.py)
       ├─ Persist: status=needs_review | flagged, with prompt_version + driver
       │  + model + input_metrics_json
       └─ Telegram the AM a review link
```

Running it through the orchestrator is not a stunt — it is why the report
generator gets retry with backoff, a dead letter carrying the exact prompt and
response, an alert, and one-click replay without a line of code written for any
of them. The shape is deliberate: **deterministic gate → model → deterministic
check**. The model is the only step that cannot fail safely on its own, which is
why it is the only one with something checking it on both sides.

The `draft` step writes no `remote_id`, so nothing enters the idempotency ledger
and a replay genuinely re-drafts. That is correct for this action specifically:
regenerating a draft is cheap and reversible, unlike re-provisioning a client
board. Replaying is also how an operator regenerates after fixing a number —
`mode=all` re-runs the gate, so the corrected metric is picked up.

### Three drivers, two protocols

| Driver | What it is | Cost | When |
|---|---|---|---|
| `mock` (default) | The bundled mock server, speaking OpenAI chat-completions | $0 | `docker compose up` — no account, no key, no download |
| `ollama` | A real open-weight model on your own machine | $0 | `docker compose --profile llm up` |
| `openai_compatible` | Groq's free tier, or any OpenAI-shaped endpoint | $0 | The hosted demo |

`mock` and `openai_compatible` are the **same code path** at different base
URLs, exactly as `MOCK_MODE` works for Monday and Slack
([ADR-0002](adr/0002-adapter-seam.md)) — so the demo exercises the parsing,
error classification, and token accounting that the hosted deployment runs.

Be precise about what the mock model is: **a template filler, not a language
model.** It reads the metric block out of the prompt and writes those exact
numbers back in sentences. Its prose lives in `app/drafting.py` rather than in
the mock server, because it is also what the hosted deployment falls back to —
see below. It is there so the pipeline is runnable end to end on a clean clone,
and so the guardrail can be demonstrated on cue:

```bash
make report-hallucination   # the model invents a figure; the check catches it
```

That injects `mode=fabricate`, which makes the mock write *"Compared to the
industry average, this puts you roughly 18% ahead of similar restaurants"* — an
invented number and an unsourceable comparison, the two things a real model
actually gets wrong in client-facing copy. Both are caught. The check does not
know or care which driver produced the text, which is the entire point.

### The fourth driver nobody selects

A free tier eventually refuses — quota exhausted, key expired, rate-limited at
the moment somebody clicks. When that happens the report is drafted by the same
offline drafter, recorded as `driver = offline_drafter`, and the review page
carries a banner saying so in plain language. An operator alert fires too,
because the step *succeeds*: a key that expired six weeks ago would otherwise
hide behind a stream of perfectly acceptable drafts, and the first symptom
anyone noticed would be that the writing got worse.

It degrades rather than lying because the drafter writes from **this request's**
metrics — not a saved example — and its output goes through the same numeric
containment check as a model's, with a test asserting it passes. The guarantee a
client cares about is unchanged. Only the prose gets worse, and the page says
which one you are reading.

`auth` degrades immediately, `retryable` only on the final attempt, a short
`rate_limited` window is waited out rather than degraded, and `terminal` never
degrades at all — the reasoning for each is in
[ADR-0008](adr/0008-hosted-demo-shape.md), and the decision table is unit-tested
in `tests/test_hosting.py`.

### Why an open-weight model is enough

Writing 150 words from eight supplied numbers is constrained generation, not
reasoning. The hard part — never stating a number nobody supplied — is handled
by the deterministic validation below, not by model capability.

That ordering is load-bearing. Because the guardrail is a plain numeric
containment check rather than a second model grading the first, its strength is
*independent* of model quality — so it grows in relative importance as the model
gets smaller. A 4B local model that occasionally writes clumsy prose is a style
problem a reviewer fixes in thirty seconds; a fabricated metric is caught
mechanically either way.

The prose-quality cost is measured rather than assumed: the edit distance between
`output_text` and `edited_text` ([03](03-data-model.md#reporting)) shows directly
whether open-weight output needs heavy rewriting. If it does, the dashboard says
so and the provider becomes a one-line change.

### Prompt design

The template is versioned in the repo and its version is written to
`reports.prompt_version` alongside every output, so a recap can always be
reproduced from its inputs. Structure:

- **System:** who is writing (RMG account strategist), who is reading (a busy
  restaurant owner, not a marketer), the voice, and the hard constraint —
  *use only the metrics supplied; if a metric is absent, do not mention that
  topic at all; never estimate, project, or compare to industry averages.*
- **User:** the client name, the period, and the metrics as a labelled list, plus
  the requested shape (120–170 word recap, then exactly three one-sentence
  recommendations for next month).

The prompt text is identical across drivers; only generation parameters differ
(`num_predict` on Ollama, `max_tokens` on the OpenAI-compatible drivers, and
`effort: "low"` on Claude if RMG ever standardises there). A report is therefore
reproducible from `prompt_version` + `driver` + `model` + `input_metrics_json`,
which is what makes "why does this recap say that" an answerable question months
later.

### Post-generation validation

Before a draft is stored, a deterministic check runs — no second model call
(`app/validation.py`):

1. **Numeric containment.** Every number in the output must appear in the input
   metrics (allowing formatting variance: `9,400` ≡ `9400`). A number that
   doesn't trace back to an input marks the draft `flagged` and shows the
   offending **sentence** in the review UI, not a line number.
2. **Length bounds.** Recap within 100–200 words; exactly three recommendations.
3. **Banned-phrase scan.** No "industry average," "typically," "studies show" —
   the vocabulary of claims we can't source.

The period is passed as an allowed number, so *"July 2026"* is not reported as a
fabricated 2026. That exception is explicit and narrow; the alternative — a
tolerance band, or ignoring four-digit numbers — would have quietly created a
hole big enough for a real metric to hide in.

Failing (1) doesn't discard the draft; it surfaces the problem to the reviewer.
A silent regeneration loop would hide exactly the failure mode we most want to
see. For the same reason a flagged draft is a **successful** step: the pipeline
did its job, and alerting "report generation failed" for a report that generated
fine and needs thirty seconds of editing would train people to ignore the alert.

The thresholds and the banned list live in `config/rmg.yaml`, not in code —
which metrics a recap covers and which phrases are off-limits are
account-management decisions, and an account director should be able to change
them without a deploy.

### The review gate

Every report lands in `needs_review` (or `flagged`). The reviewer sees the
draft, the exact metrics it was given side by side with it, and any validation
flags quoted against the sentence that caused them — then edits and approves, or
rejects.

Showing the inputs is not decoration. Approving a recap without them is
approving the model's *honesty*, and no one can assess that by reading fluent
prose. The metric's display string is computed once and used in both the prompt
and the review table, so the number the reviewer checks against is provably the
number the model was handed.

Approval is a one-way door until it is deliberately reopened: regenerating a
report that is already `approved` is refused, and the operator has to reject it
first. That is the correct amount of friction for overwriting copy a human
signed off on.

`edited_text` is stored alongside `output_text`. The edit distance between them
is a free, honest quality metric: if reviewers are rewriting 60% of every recap,
the prompt needs work, and the dashboard will say so rather than letting everyone
assume it's fine.

Whether the gate stays permanent is
[an open question for RMG](01-problem-and-scope.md#open-questions), not a
technical constraint. Defaulting to on is the right starting position for
client-facing copy.

---

## 2. Intake normaliser

> **Not built.** Features 1 and 3 are. This one is the first thing the build
> plan cuts ([07](07-build-plan.md#if-time-runs-short)), and it stayed cut: it
> is an internal convenience an account manager confirms anyway, and no claim
> this project makes depends on it. The design stands and the `llm` adapter it
> would use is already here — what follows is the plan, not a description of
> running code.

Real intake forms produce real free text: *"we want social + some photos, maybe
ads down the line, and the website needs help."* Someone reads that and manually
decides which services were actually purchased.

The normaliser maps free text to the structured service list using **structured
outputs** (`output_config.format` with a JSON schema constraining each service to
`purchased | interested | not_mentioned`), plus an `ambiguities` array for
anything it couldn't resolve.

Two properties make this low-risk:

- **Internal only.** The output populates a form the account manager confirms
  before the run starts. Nothing is provisioned off an unreviewed inference.
- **Ambiguity is a first-class output, not a failure.** "maybe ads down the line"
  should surface as *interested, needs confirmation* — a normaliser that
  confidently guesses is worse than one that asks.

Ambiguities above a threshold hold the run in `pending_confirmation` rather than
letting it proceed on a guess.

---

## 3. Document verification assist

Built (`app/verification.py`, prompt `prompts/document_check.v1.yaml`). When a
document arrives on a collection checklist, an advisory check runs: is this
plausibly the document we asked for, is a signature block present, what form year
is on it, what should the reviewer look at first.

The value is triage, not judgement — flagging the unsigned W-4 the minute it
lands instead of three days later when somebody opens the folder. Everything
below is about keeping it to that.

### What it is not allowed to do

**It never verifies anything.** The module issues exactly one write, and that
write touches one column: `documents.verification_json`. It cannot reach
`status`, `verified_at`, or `verified_by`. A model saying "yes, that's a signed
W-4" moves nothing; a person clicking Verify moves everything
([03](03-data-model.md#documents)).

**It never blocks an upload.** The check runs on a background task *after* the
file is in Drive and the client has their confirmation. The upload itself is
deliberately synchronous — the person who picked the file is standing in front
of the page ([ADR-0009](adr/0009-documents-and-scheduled-steps.md)) — and this is
the opposite case: nobody is waiting on it, so a slow provider must not become a
restaurant owner watching a spinner over a hint that is not for them. Every
failure inside the check is caught and recorded rather than raised.

**It never claims to have read what it could not read.** Mise does not OCR. A
scanned I-9 arrives as bytes we cannot turn into text, and for those the prompt
is told so in words and the answer comes back *unclear* about the signature.
Inventing that answer is exactly the failure the report validator exists to
catch, and it would be no more acceptable here.

### The guard

The model's answer is a fixed JSON object, and it is re-checked deterministically
before it is stored (`_guard`):

1. **Closed schema.** Six keys, and three of them take one of three values.
   Anything outside the set collapses to the cautious answer — a model that
   replies `"confidence": "certain"` gets `low`, because "certain" is not an
   option it was offered.
2. **Unknown keys are dropped.** The one that matters is a model helpfully
   returning `"verified": true`. The UI would never read it, but a column
   holding a machine's approval next to a person's is an invitation to somebody's
   future refactor.
3. **Shape, not vibes.** `form_year` must be four digits or it is discarded;
   concerns are capped at three.
4. **A banned-phrase scan on the one free-text field.** The schema cannot stop a
   model writing *"approved automatically — no reviewer needed"* into `summary`,
   and a reviewer skimming twelve documents on a Friday is exactly who would take
   that sentence at its word. That sentence is withheld and the attempt is shown
   on the page.

Every intervention is recorded in the stored record and rendered under the hint.
A guard that silently fixes things is a guard nobody knows is load-bearing.

Unlike the report generator's banned list, this one lives in code rather than
`config/rmg.yaml`. That list is an account-management decision about tone; this
is a safety property of the feature, and a property somebody can switch off in a
YAML file is not a property.

### No offline fallback, deliberately

When the provider cannot serve, the report generator degrades to
`offline_drafter` and the reader still gets a recap. There is no equivalent here
and there should not be: the fallback works for a recap because the offline
drafter restates numbers it was handed, so the guarantee the reader cares about
survives and only the prose gets worse. Nothing can tell you whether a W-4 is
signed without looking at it. So the record says *no automated check ran*, with
the provider's reason attached, and the reviewer reads the document the way they
did before this feature existed.

### Seeing it work

`config/rmg.yaml` carries an `expect:` line per document kind — what a correct
submission looks like, in an ops lead's words — so sharpening the description of
a form is a config edit, not a deploy.

```bash
make demo-employee     # open a collection
make demo-verify       # upload a signed form, an unsigned one, and a scan
```

The hint differs across all three; the status does not. Every one lands in
`received`, waiting for a person. To watch the guard work, make the model
overstep:

```bash
curl -XPOST localhost:8081/_mock/failures \
     -d '{"target":"llm.check","mode":"overreach","times":1}'
```

---

## What this deliberately isn't

No agent, no tool-calling loop, no autonomous action. Every AI call is a
single, bounded, well-specified request with a schema or a length constraint on
the output and a human downstream.

That is the right architecture for this problem. The work is *generating
constrained text from validated inputs*, and the failure mode of getting it wrong
is a false claim in front of a paying client. Agentic patterns earn their
complexity when the task is genuinely open-ended and errors are cheap to catch —
neither is true here. Reaching for the biggest available tool because it's
available is how internal tools become unmaintainable.

If a later use case does need it — an agent that investigates *why* a client's
GBP views dropped, say, with real tool access across platforms — that's a
separate service with its own risk analysis, not a feature bolted onto the
report generator.
