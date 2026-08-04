# 08 — Demo script

A six-minute walkthrough, in the order that makes the argument. Written as a
recording script, and equally usable as a self-guided tour of the live link.

The ordering is the point: **the failure path comes before the happy path.**
Anyone can show a form filling in a Monday board. What distinguishes this
project is what it does when step four of nine returns a 500 and the webhook
redelivers, so that is what gets the airtime.

Everything below runs against either the hosted link or a local
`docker compose up`. Where the two differ, both commands are given.

```bash
# hosted
export MISE_URL=https://<the-link>
export MOCK_URL=$MISE_URL/mock-api

# local
export MISE_URL=http://localhost:8080
export MOCK_URL=http://localhost:8081
```

---

## 0:00 — What it is (30s)

> Mise runs the two workflows a hospitality marketing agency repeats most:
> onboarding a client, and the monthly performance report an account manager
> writes by hand. It is one orchestrator running both — a webhook comes in, a
> durable run is created, steps execute against real HTTP APIs, and anything
> that exhausts its retries lands in a dead-letter queue with an alert and a
> one-click replay.

Open `/`. The tiles: runs by status, Monday's API budget, open dead letters.

**If this is the hosted link, mention the cold start** — a free instance sleeps
after fifteen minutes, and the first request takes 30–60 seconds. Better said
out loud than discovered.

## 0:30 — One run, and the nine steps that didn't happen (60s)

```bash
make demo
```

Open the run. **Point at the skipped steps first.**

> This client bought 3 of the 12 service lines, so there are 18 step rows: 9
> that ran and 9 recorded as `skipped`, each showing the `when:` condition that
> skipped it. "Why was there no Google Ads task?" should be answerable from the
> run, not from someone's memory.

Then open a step's attempt inspector.

> This is the exact request and response of every vendor call. Credentials are
> already redacted — not on the way out to the screen, but before the row was
> written.

## 1:30 — Break it on purpose (90s)

```bash
make demo-failure        # Monday rejects every create_item, forever
```

Watch the run go to `needs_attention`. Open it.

> Three things to notice. The step retried with backoff before it gave up —
> and the timeline shows the attempts. The run is `needs_attention`, not
> `failed`, because it partially succeeded and that changes what a human does
> next. And the dead letter carries the request and response that caused it.

If a Telegram token is configured, show the phone.

> The alerting is real even though the provisioning is mocked. That is
> deliberate: a Telegram bot takes sixty seconds and no OAuth, so the failure
> demo works for anyone who clones the repo.

Then fix the vendor and press **Replay failed**:

```bash
make reset
```

> Only the failed step and its blocked dependents run again. The six that
> already succeeded short-circuit on their idempotency ledger entries.

## 3:00 — Prove it rather than claiming it (60s)

```bash
make prove-idempotency
```

Let the 14 checks scroll.

> Four separate routes to a duplicate client board — concurrent redelivery, a
> worker killed mid-flight with vendor calls open, a full replay from scratch,
> and a vendor that fails and recovers. None of them produces one. Step two is
> a real `kill -9`, and it submits a *new* run rather than replaying the old
> one, because a replay would short-circuit on the ledger and leave nothing in
> flight to interrupt.

## 4:00 — The AI feature, and why it is safe (90s)

Run the refusal **first**. It is the better demo.

```bash
make report-blocked
```

```
failed     metrics_gate  cannot generate report — missing metric(s): email_open_rate;
                         not yet validated by a human: website_sessions
pending    draft
pending    review_gate
```

> The model was never called. A recap with a hole in it is worse than no recap,
> and a model asked to write around a missing number will fill it. The refusal
> dead-letters like any other terminal failure, so it alerts, carries the
> missing names, and replays the moment the number lands.

Then the hallucination:

```bash
make report-hallucination
```

> Every number in the draft has to be one of the numbers that went in. It is a
> plain containment check, so its strength does not depend on model quality —
> which is what makes running a free 8B model an engineering decision rather
> than a compromise. And the flagged draft is *stored*, not discarded: a silent
> regeneration loop would hide exactly the failure this exists to surface.

Open the report page. Draft on the left, the metrics it was given on the right.

> Approving without seeing the inputs would be approving the model's honesty,
> which is not something anyone can assess by reading fluent prose.

## 5:30 — The part that generalises (30s)

> The report generator is a **workflow on the same orchestrator**, not a second
> pipeline — three steps: deterministic gate, model, deterministic check. It
> got retry, dead-lettering, alerting and replay without a line of code written
> for any of them, because it is a workflow rather than a special case in the
> engine.
>
> Everything you have seen costs nothing to build, run, or host. No paid
> dependency, no credit card, and `docker compose up` produces all of it with
> no account and no network access.

---

## Optional: the fallback, if you want to show it

Worth 30 seconds if the audience is technical. Set a bad key and regenerate:

```bash
LLM_DRIVER=openai_compatible LLM_API_KEY=nonsense docker compose up -d app
make report
```

> Groq returns a 401, it is classified as an auth failure, the exchange is in
> the attempt inspector, and the report is drafted from the metrics locally —
> labelled on the page as written by a template, and alerted on. It degrades in
> the open rather than showing a spinner or a dead letter.

## Before recording, or before sending the link

```bash
make verify-deploy MISE_URL=https://<the-link>
```

18 checks: it is awake and the worker is ticking, demo data seeded for last
month, the mock APIs answer over the mount, a signed webhook settles green, a
report generates and passes validation, the refusal still refuses, and
`/metrics` answers. It also warns — rather than fails — when the draft came
from a template instead of a language model, which is the state a deployment
lands in when nobody set `LLM_API_KEY`.
