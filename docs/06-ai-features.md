# 06 — AI Features

Three AI surfaces, ordered by how much time they save per unit of risk they add.
All three run **server-side** through one pluggable `llm` adapter — Ollama
locally, Groq's free tier when hosted, both at zero cost
([ADR-0007](adr/0007-open-source-stack.md)). None of them can send anything to a
client without a human clicking approve.

| # | Feature | Saves | Risk | Priority |
|---|---|---|---|---|
| 1 | Monthly performance report | ~45 min × clients × 12/yr | Client-facing copy | P0 |
| 2 | Intake normaliser | ~10 min per new client | Internal only | P1 |
| 3 | Document verification assist | ~5 min per document | Internal, advisory | P2 |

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

```
scheduled (1st of month) or on-demand
  ├─ Load client_metrics for (client, period)
  ├─ Assert every required metric present and validated_by IS NOT NULL
  │    └─ else → status=blocked, Slack the account manager the missing list
  ├─ Render locked prompt template (versioned, stored with the output)
  ├─ Reserve LLM token budget (Groq: 6,000 TPM ≈ 2 reports/min) — queue, don't fan out
  ├─ llm adapter → ollama (local) | groq free tier (hosted)
  ├─ Post-generation validation (below)
  ├─ Persist report: status=needs_review, with prompt_version + model + inputs
  └─ Telegram the AM a review link
```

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

Before a draft is stored, a deterministic check runs — no second model call:

1. **Numeric containment.** Every number in the output must appear in the input
   metrics (allowing formatting variance: `9,400` ≡ `9400`). A number that
   doesn't trace back to an input marks the draft `flagged` and highlights the
   offending sentence in the review UI.
2. **Length bounds.** Recap within 100–200 words; exactly three recommendations.
3. **Banned-phrase scan.** No "industry average," "typically," "studies show" —
   the vocabulary of claims we can't source.

Failing (1) doesn't discard the draft; it surfaces the problem to the reviewer.
A silent regeneration loop would hide exactly the failure mode we most want to
see.

### The review gate

Every report lands in `needs_review`. The reviewer sees the draft, the exact
metrics it was given, and any validation flags — then edits and approves, or
rejects with a reason.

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

When a document is uploaded to a collection checklist, an advisory check runs:
is this plausibly the requested document, does it appear complete, is a signature
block present, is it the current form year?

Output is written to `documents.verification_json` and shown to the reviewer as a
hint. **It never sets `status = 'verified'`.** `verified_by` is always a person —
enforced in the schema, not by convention ([03](03-data-model.md#documents)).

The value here is triage, not judgement: flagging the unsigned W-4 the moment it
arrives instead of three days later when someone opens the folder.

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
