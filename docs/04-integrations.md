# 04 — Integrations

Every platform below has at least one behaviour that breaks the obvious
implementation. This document is where those live, because the difference
between a demo and a system is whether these were found before or after launch.

---

## Form vendors — *intake*

**Route:** `POST /forms/{provider}/{workflow}` (`app/forms.py`)
**Mapping:** `config/form_mappings.yaml`

The submission is where a run comes from, and it is the one integration whose
payload nobody here designed. See
[ADR-0010](adr/0010-form-intake-bridge.md) for why this is a route rather than a
Make scenario.

### The one that will bite you

**A form sends what the respondent saw, not what the workflow tests.** A client
ticks `"Social Media Management"`; `when:` tests
`'social_media_management' in services`. Skip the translation and every service
task evaluates false — the run succeeds, the board is created, and not one task
is on it. Nothing is red, because nothing failed.

That is why an option with no entry in the `choices` table is a **400 naming the
option** rather than a value quietly dropped. Typeform retains the response and
its panel has a resend, so the recovery is: add the line, resend. The
alternative — accept and drop — produces a client who bought a service that no
one was ever assigned.

### Typeform

**Auth:** `Typeform-Signature: sha256=<base64>`, HMAC-SHA256 over the raw body.

Three things differ from our own scheme, and each one costs an afternoon if
assumed away:

- **Base64, not hex.** Verifying with `hexdigest()` fails every request.
- **No timestamp header,** so there is no skew window to enforce and a captured
  delivery replays forever. Replay protection comes from the event key instead:
  `form_response.token` is the run's dedupe key, so a replay is a `duplicate`.
- **Answers are keyed by field, typed by answer.** `answers[].field.ref` is the
  stable identifier — `field.id` changes when a question is deleted and re-added,
  which is exactly when nobody remembers to update the mapping. The value lives
  under the answer's own type (`text`, `email`, `choices`, …).

Hidden fields (`form_response.hidden`) are read as answers too, which is how a
form URL can carry a value the respondent never sees.

### Google Forms

**Auth:** Mise's own scheme — `X-Mise-Signature` + `X-Mise-Timestamp`.

Google Forms has no webhook. The sender is an Apps Script trigger the agency
owns, and because Apps Script has `Utilities.computeHmacSha256Signature` it can
produce a real body signature rather than carrying a bearer token:

```javascript
function onSubmit(e) {
  const answers = {};
  e.response.getItemResponses().forEach(r => {
    answers[r.getItem().getTitle()] = r.getResponse();   // title, not entry ID
  });

  const body = JSON.stringify({ event_id: e.response.getId(), answers });
  const ts = String(Math.floor(Date.now() / 1000));
  const secret = PropertiesService.getScriptProperties().getProperty('MISE_SECRET');
  const mac = Utilities.computeHmacSha256Signature(ts + '.' + body, secret);
  const hex = mac.map(b => ('0' + (b & 0xff).toString(16)).slice(-2)).join('');

  UrlFetchApp.fetch(MISE_URL + '/forms/google_forms/client_onboarding', {
    method: 'post',
    contentType: 'application/json',
    payload: body,
    headers: { 'X-Mise-Signature': 'sha256=' + hex, 'X-Mise-Timestamp': ts },
  });
}
```

Two gotchas worth stating: `getResponse()` returns an **array** for a checkbox
grid and a **string** for everything else, which is why the mapping accepts both
shapes; and the script keys answers by **question title**, so renaming a question
in the form breaks the mapping — the aliases list in `form_mappings.yaml` is
where a rename is absorbed without a deploy.

### Adding a provider

Two functions and a line in `PROVIDERS` — a verifier and an extractor,
deliberately the same shape as the adapter registry.

---

## Monday.com

**API:** GraphQL, single endpoint `https://api.monday.com/v2`
**Auth:** `Authorization: <token>` header. Admin/member personal API token, or an
app token via OAuth. Guests can't use personal tokens — OAuth or a short-lived
token only. Viewers, deactivated users, and unconfirmed emails have no API access
at all, which matters when picking the service account.

### The one that will bite you

**`create_item` has no idempotency guarantee.** The API documents no dedupe
mechanism and no request-level idempotency key. Retry a `create_item` mutation
and you get a second identical task on the client's board.

This is not hypothetical. Webhook redelivery, worker crash-and-resume, and manual
replay all produce retries by design. Mise handles it in three layers:

1. **Ledger check** — `remote_refs` lookup on the step's deterministic
   idempotency key before the call is made ([05](05-reliability.md#level-2--step-level-idempotency)).
2. **Search-before-create** — for board and item creation, query for an existing
   object matching the natural key first. Covers the case where the process died
   between the vendor call succeeding and the ledger write committing.
3. **Ledger write in the same transaction** as the step status update, so the
   window in (2) is as small as SQLite can make it.

### Rate limits — two dimensions, not one

| Limit | Value |
|---|---|
| Complexity (personal token) | 10M points/min combined read+write (1M on trial/free) |
| Complexity (app token) | 5M points/min read **and** 5M write, separately |
| Max single query | 5M complexity points |
| Daily calls | 1,000 (Free/Basic/Standard) · 10,000 (Pro) · 25,000 (Enterprise) — resets midnight UTC |
| Requests/min | 1,000 (most plans) · 2,500 (Pro) · 5,000 (Enterprise) |
| Board creation | 40 mutations/min |

Two things follow. First, a rate-limited request only counts as **0.1 calls**
against the daily quota — the API is explicitly designed to reward correct retry
behaviour, so honouring `retry_in_seconds` from the error body is cheaper than
guessing. Second, on a Standard plan 1,000 daily calls is not a large budget when
each onboarding is ~12 mutations; the `rate_budget` table exists so the adapter
throttles before it hits the wall rather than after.

Queries include a `complexity { before after }` field to read remaining budget —
Mise requests it on writes and records the value. **Both dimensions are checked
before the call, not just the daily one** (`app/budget.py`): complexity is the
half a paginated search-before-create spends fastest, and a budget that is
measured and displayed but only ever reacted to is a one-dimensional budget with
a two-dimensional dashboard. Mise's defaults are the free/trial floor — 1,000
calls a day and 1M points a minute — which is one environment variable to raise
once RMG's plan is known.

### Mutations used

```graphql
mutation { create_board(board_name: $name, board_kind: private,
                        template_id: $tid) { id } }

mutation { create_item(board_id: $bid, group_id: $gid, item_name: $name,
                       column_values: $json) { id } }
```

`column_values` is a **JSON-encoded string**, not a GraphQL object — a common
source of 400s. Column IDs are per-board and must come from config, not from
hardcoded guesses; see [open question 1](01-problem-and-scope.md#open-questions).

**Known gap: `due_in_days` is the only date input the adapter takes**, and it
counts from when the step runs. Employee onboarding wants dates relative to the
*start date* — an offer signed six weeks early currently produces a laptop order
dated from the signature. The fix is a `due_on:` input alongside it, which is an
adapter change rather than an engine one; it is recorded here rather than made,
because `employee_onboarding.yaml` was written to prove that a new workflow
needs no code at all ([07](07-build-plan.md#milestone-4--employee-onboarding--documents-3h--built-last)).

**Errors:** `ComplexityException` (back off, read `retry_in_seconds`),
`Minute limit rate exceeded` (honour `Retry-After`), and — importantly — GraphQL
returns **HTTP 200 with an `errors` array** for many failures. The adapter
classifies on the body, not the status code. Treating 200 as success is the
second-most-likely bug in a Monday integration.

---

## Slack — *provisioning*

**Role in Mise:** workspace provisioning only — channel creation, owner
invitation, kickoff post. Operational alerting goes to Telegram instead; see
[ADR-0007](adr/0007-open-source-stack.md) for why the two are split.

**API:** `https://slack.com/api/*`, JSON over HTTPS
**Auth:** Bot token (`xoxb-`), which survives the installing user being
deactivated — the right choice for an unattended service.
**Cost:** free. API access is not gated behind Slack's paid product tiers; the
free plan's 90-day history limit affects message retention, not bot capability.

### Required bot scopes

| Method | Scope |
|---|---|
| `conversations.create` | `channels:manage` |
| `conversations.invite` | `channels:manage` (+ `users:read` to resolve emails → IDs) |
| `chat.postMessage` | `chat:write` |
| `users.lookupByEmail` | `users:read.email` |

Adding a scope requires reinstalling the app to the workspace — worth knowing
before the demo, not during it.

### Gotchas

- Slack returns **HTTP 200 with `{"ok": false, "error": "..."}`** on failure.
  Same lesson as Monday: classify on the body.
- `name_taken` on `conversations.create` is **not an error** for our purposes —
  it means a prior attempt succeeded. The adapter treats it as success and
  resolves the existing channel ID, which is idempotency handed to us for free.
- Channel names are lowercase, ≤ 80 chars, no spaces or periods. The slugify
  filter in the workflow template handles it; `Vine & Oak Tavern` →
  `client-vine-oak-tavern`.
- Tier 2 rate limit (~20 req/min) on `conversations.create`. Fine for onboarding
  volume, but the adapter honours `Retry-After` anyway.

---

## Telegram — *notifications*

**Role in Mise:** every alert that needs to reach a human — dead-letter
notifications, run failures, report-ready-for-review pings, document-collection
reminders.

**API:** `https://api.telegram.org/bot<token>/*`
**Auth:** a bot token from @BotFather. No OAuth, no app review, no workspace.
**Cost:** free, unlimited.

### Why not use it for provisioning too

**A Telegram bot cannot create a group, and cannot add users to a group** — users
must join voluntarily. The onboarding workflow's "create `#client-{name}` and
invite the four department owners" step is therefore impossible via the Bot API.
Doing it anyway would require an MTProto userbot driven by a real user session
and phone number, which is a materially worse security story for a marginal gain.

So Telegram does the job it is unmatched at — reaching a person with sixty
seconds of setup — and Slack keeps the job it is actually built for.

### Methods used

| Purpose | Method |
|---|---|
| Send an alert | `sendMessage` (`chat_id`, `text`, `parse_mode=MarkdownV2`) |
| Deep-link a run | Inline keyboard button → dashboard URL |
| Verify config at boot | `getMe` |

### Gotchas

- **`chat_id` must be discovered, not guessed.** The bot has to be messaged (or
  added to a group) once, then the ID is read from `getUpdates`. Mise exposes
  `make telegram-chat-id` to do this, because it's the single most common
  first-run stumble.
- **`MarkdownV2` escaping is strict.** `_ * [ ] ( ) ~ > # + - = | { } . !` all
  require backslash-escaping, including inside otherwise-plain text. An
  unescaped `.` in a client name returns 400. The adapter escapes centrally
  rather than at each call site.
- Rate limits: ~30 messages/sec overall, ~20/min to a single group. Alert volume
  is nowhere near this, but a retry storm could be — so alerts are deduplicated
  per `(run_id, step_id, error_class)` with a cooldown window. An alerting system
  that floods during an incident is an alerting system people mute.
- HTTP 200 with `{"ok": false, "description": "..."}` on failure, same as Slack.

---

## Google Drive

**API:** Drive v3
**Auth:** Service account with a JSON key.

### The one that will bite you

**Service accounts have no storage quota of their own.** A service account
creating a file in "its own" Drive fails with
`403 storageQuotaExceeded` — including when that Drive is completely empty,
which makes the error message actively misleading.

Three fixes exist. The free-stack constraint rules out the usual one.

1. **Shared Drive** — add the service account as a member; storage is charged to
   the organisation. Clean, and the standard answer. **But Shared Drives are a
   Google Workspace Business Standard+ feature**, so this path costs money and is
   unavailable on a personal account. It is the right production answer *if RMG
   already has Workspace*, and the adapter supports it via
   `GDRIVE_SHARED_DRIVE_ID` + `supportsAllDrives=true`.
2. **OAuth user credentials** — the app acts as a real Google user against their
   own My Drive (15 GB free on a personal account). No Workspace licence, no
   quota problem. Costs a one-time consent flow and refresh-token storage.
   **This is the default**, because it keeps the stack free
   ([ADR-0007](adr/0007-open-source-stack.md)).
3. **Domain-wide delegation** — service account impersonates a Workspace user.
   Most powerful, largest blast radius, requires Workspace admin. Reserved for
   employee onboarding if account provisioning lands in scope.

The adapter reads whichever is configured and fails loudly at boot if neither is,
rather than at step 2 of a client's onboarding.

### Uploading a collected document

Drive is also where uploaded documents go: the client posts a file to the
tracker, and Mise streams it into that run's folder and keeps only the file ID
and link ([ADR-0009](adr/0009-documents-and-scheduled-steps.md)). That is a
different endpoint from everything else here — `/upload/drive/v3/files` rather
than `/drive/v3/files` — with `uploadType=multipart` and a `multipart/related`
body carrying JSON metadata in one part and the bytes in the other. The mock
parses that body rather than accepting anything, because a mock that waves a
malformed upload through proves nothing about the request Google will see.

The file itself never reaches `step_attempts`: the recorded request carries the
metadata and a byte count. An attempt inspector is a debugging tool, and a
megabyte of base64-mangled PDF in a database row helps nobody.

### Other limits

- 750 GB/day upload per user across My Drive and all Shared Drives.
- Folder creation is `files.create` with
  `mimeType: application/vnd.google-apps.folder` and a `parents` array.
- Drive **allows duplicate folder names in the same parent** — there is no unique
  constraint to lean on, so folder creation gets the same
  search-before-create treatment as Monday items.
- Uploads are deliberately **not** in the idempotency ledger. Two uploads of the
  same document are two real files, and the second one is usually the corrected
  version — deduplicating them would silently discard it.

---

## Google Business Profile

**Not called in v1.** Documented here because the reason is the design decision.

Enabling the API in a Google Cloud project is *not* the same as having access.
Google requires a separate, manual, one-time approval before granting a project
any quota at all: an unapproved project sits at **0 QPM**, and approval shows up
as 300 QPM. The application form gates on managing a **verified** Business
Profile that has been **active for 60+ days**, with a website listed on it.
Because the data is user-owned rather than project-owned, auth is **OAuth 2.0**,
not a service account — which means a consent flow and refresh-token storage,
not a key file.

Realistic lead time is days to weeks. Building v1's reporting path on an API
that returns nothing until a human at Google approves a form is how a working
demo becomes a broken one. v1 reads from `client_metrics` with
`source = 'manual' | 'sheet'`; the adapter seam for `source = 'gbp_api'` is
already in the schema, so switching over post-approval is a new adapter, not a
redesign.

Same reasoning applies to Meta and Google Ads: both need OAuth, app review, and
per-client access grants. All three are v2, and all three are *scheduling*
problems rather than engineering problems — which is precisely why they should be
started early and designed around, not blocked on.

---

## Email / SMS

**v1:** the adapter writes scheduled sends to a local `scheduled_messages` table
and the dashboard shows them. This is honest — it demonstrates the orchestration
and sequencing without pretending to a provider integration that isn't wired up.

**v2:** swap the adapter body for the real ESP. RMG's stack determines which
(GoHighLevel, Klaviyo, Twilio, Gmail API); the workflow YAML doesn't change.

---

## LLM providers

One `llm` adapter, three drivers, selected by environment variable. Every call is
**server-side**; no key ever reaches a browser.

That last point is worth stating because the earlier draft of this project called
`api.anthropic.com` directly from client-side JavaScript with no key at all —
which works only inside a sandbox that injects auth, and 401s everywhere else. A
generated report that fails in front of the person evaluating it is worse than no
report.

| Driver | Config | Cost | Used for |
|---|---|---|---|
| `mock` | — | **$0** — offline, no account, no download | **`docker compose up` default** |
| `ollama` | `LLM_MODEL=qwen3:4b` | **$0** — MIT, offline, no account | `docker compose --profile llm up` |
| `openai_compatible` | `LLM_BASE_URL=https://api.groq.com/openai/v1`<br>`LLM_MODEL=llama-3.1-8b-instant` | **$0**, no card | **Hosted demo default** |
| `openai_compatible` | `LLM_BASE_URL=https://openrouter.ai/api/v1` | $0 (50 req/day) | Documented fallback |
| `offline_drafter` | not selectable | $0 | What a failed provider degrades to ([ADR-0008](adr/0008-hosted-demo-shape.md)) |

Anthropic and OpenAI's own APIs are **not** currently reachable: neither is
OpenAI-compatible in the shape the `openai_compatible` driver expects, and
neither driver has been written. Each is roughly twenty lines against the same
seam. ADR-0007 records the running cost if RMG wanted one (~$0.025/report on
Claude).

**There is no paid dependency.** Provider selection reasoning — including why
Groq over Google AI Studio despite AI Studio's higher limits — is in
[ADR-0007](adr/0007-open-source-stack.md).

### Groq — hosted default

**Endpoint:** `https://api.groq.com/openai/v1` (OpenAI-compatible, so one driver
covers Groq, OpenRouter, and most others)
**Auth:** API key, no credit card
**Limits (per model, verified 2026-08-04):**

| Model | RPM | Req/day | Tokens/min | Tokens/day |
|---|---|---|---|---|
| **`llama-3.1-8b-instant`** — used here | 30 | **14,400** | 6,000 | 500,000 |
| `llama-3.3-70b-versatile` | 30 | 1,000 | 12,000 | 100,000 |
| `openai/gpt-oss-120b` | 30 | 1,000 | 8,000 | 200,000 |

Limits are published **per model**, not per provider — a distinction that cost
this document a correction, since an earlier draft quoted the 8B model's daily
allowance while implying any model would do. The 8B model is chosen for the
14,400/day, because a demo link has to still work in three months
([ADR-0007](adr/0007-open-source-stack.md#which-groq-model-and-why-the-small-one)).

The token limit binds before the request limit. A report is ~1.5K in + 700 out
≈ 2.2K tokens, so throughput is roughly **two reports per minute**. Month-end
generation across 50 clients therefore queues rather than fanning out — the LLM
adapter reserves a token budget from the same `rate_budget` table built for
Monday's complexity limits ([03](03-data-model.md#operations)) and defers when
the window is spent. One mechanism, two consumers.

Rate limits apply at the **organisation** level, so issuing extra API keys does
not raise them — worth knowing before trying that as a workaround.

Groq serves open-weight models only (Llama, Qwen, gpt-oss class). Model IDs live
in configuration, never in application code, because Groq's catalogue rotates and
a hardcoded model ID is how an integration breaks quietly six months later. A
retired model ID returns a terminal error the adapter classifies and
dead-letters, rather than retrying it five times — and `make verify-deploy`
catches it before a reviewer does.

### Why open-weight is sufficient

Producing 150 words of clean prose from eight supplied numbers is constrained
writing, not reasoning. Correctness — never stating a number nobody supplied — is
enforced by the deterministic post-generation validation in
[06](06-ai-features.md#post-generation-validation), a plain numeric containment
check whose strength is independent of model quality. The guardrail carries the
correctness burden; the model only has to write well.

### Anthropic driver

Retained and supported, though unused by default. RMG's posting names Claude, so
if they standardise on it the switch is one environment variable. Messages API,
`claude-opus-5`; the report path would set `output_config: {effort: "low"}`,
since adaptive thinking is on by default on that model and deliberation adds
nothing to a task with no deliberation in it.

For reference, the production cost if RMG did standardise on Claude: $5/$25 per
MTok works out to **~$0.025 per report**, about $1.25/month across 50 clients.
