# 01 — Problem & Scope

## The two loops

RMG sells a done-for-you service stack — social media management, professional
video and reels, food photography, graphic and menu design, influencer outreach,
Google review generation and response, listings management, Google Business
Profile management, Google Ads, SMS and email marketing, marketing automation,
and website development and management.

Every one of those clients passes through the same two repeating loops.

### Loop 1 — A new client signs

Someone has to: create a Drive folder with the right subfolder structure, spin up
a Monday.com board from the template, add a task per purchased service assigned to
the right department owner, create and populate a Slack channel, kick off the
welcome email/SMS sequence, and chase the client for the documents and account
accesses the work can't start without (GBP owner access, Meta Business Manager,
Google Ads, website admin, logo files, brand assets).

It happens per client, it's ~30–45 minutes of clicking, and the failure mode is
silent: a missed task assignment surfaces two weeks later as work that never
started.

### Loop 2 — Month-end reporting

An account manager opens four or five platforms, copies numbers into a doc,
and writes a recap the owner will actually read. Per client. Every month. The
numbers are mechanical; the writing is the part that takes the hour.

### Loop 1b — A new employee starts

Structurally identical to client onboarding — provision accounts, assign
setup tasks per department, collect signed documents, verify them — which is
exactly why it should run on the same engine rather than as a second bespoke
automation. This is the cheapest scope in the project and covers a whole
section of the role description.

## What Mise automates

| # | Capability | Loop |
|---|---|---|
| 1 | Intake webhook → durable, replayable run | 1, 1b |
| 2 | Google Drive folder provisioning (user OAuth by default) | 1, 1b |
| 3 | Monday.com board creation + per-service task assignment | 1, 1b |
| 4 | Slack channel creation, owner invitation, kickoff post | 1, 1b |
| 5 | Welcome email/SMS sequence scheduling | 1 |
| 6 | Document collection, reminders, and verification tracking | 1, 1b |
| 7 | Live onboarding dashboard + per-step audit trail | all |
| 8 | Failure detection, **Telegram alerting**, and one-click replay | all |
| 9 | AI monthly performance report, grounded in validated numbers | 2 |
| 10 | AI intake normaliser (free-text → structured services) | 1 |

## Explicitly out of scope

Naming these matters as much as naming the features — an automation project
that doesn't say no anywhere is a project that hasn't been scoped.

- **Not a CRM or project management replacement.** Monday.com stays the system
  of record for work; Mise provisions into it and reads status back out. Mise
  owns *orchestration state*, not *business state*.
- **No live GBP / Meta / Google Ads metric pulls in v1.** The Google Business
  Profile API requires a manual, per-project approval before it grants any quota
  at all (see [04 — Integrations](04-integrations.md#google-business-profile)).
  Designing around an API you can't call on day one is how demos die. v1 reads
  metrics from a structured source the team already controls; live pulls are a
  documented v2 with the adapter seam already in place.
- **No auto-send of client-facing AI copy.** Every generated report lands in a
  review state. Making this the default is a product decision, not a technical
  limitation — see [06 — AI features](06-ai-features.md#the-review-gate).
- **No multi-tenancy, SSO, or RBAC.** Single agency, trusted internal users,
  shared-secret webhook auth. Building auth infrastructure for an internal tool
  with a dozen users is the wrong trade. Two consequences worth stating plainly
  rather than leaving a reader to discover:
  - The client tracker and its document upload are reachable by anyone holding
    the run URL. A production deployment sends a signed link in the welcome
    email; this one does not
    ([ADR-0009](adr/0009-documents-and-scheduled-steps.md)).
  - **The operator surface has no login either.** The dashboard, the attempt
    inspector, and the retry and replay buttons are open to anyone who can reach
    the port — which is why the hosted demo runs against mock vendors and holds
    no real credentials. In front of RMG's real Monday and Slack tokens this is
    the first thing to add, and it is a middleware and a session table rather
    than a redesign: every operator action is already a plain form post through
    one router.
- **No email or SMS provider.** The welcome sequence and the document chase are
  materialised as state Mise owns — who to contact, when, with what — and no ESP
  sends them. The one exception is the day-9 escalation, which goes to the
  operator channel through the alerting that is already real. Adding an ESP is
  an adapter, not a redesign.
- **No custom queue broker.** SQLite plus a polling worker handles this volume by
  three orders of magnitude. See [ADR-0003](adr/0003-sqlite-and-polling-worker.md).

## How success is measured

Not "it runs." These are the numbers the dashboard reports, because a system
that can't tell you whether it's working isn't finished.

| Metric | Target | Why it matters |
|---|---|---|
| Onboarding runs completed without human intervention | > 95% | The point of the system |
| Median time from intake submission to all steps complete | < 90s | Replaces ~40 min of manual work |
| Duplicate remote objects created across all retries | **0** | The idempotency guarantee, measured |
| Mean time to detect a failed step | < 60s | Alerting works |
| Dead-letter items resolved by replay rather than manual cleanup | > 90% | Failures are recoverable, not just visible |
| Monthly reports needing more than light editing | < 30% | The AI output is actually usable |

## Open questions

Deliberately unanswered — these need RMG's input, and guessing at them would be
worse than flagging them.

1. **Monday.com template mapping.** Which board template, which group structure,
   and the column IDs for owner / due date / status. The adapter is written
   against a config file precisely so this is a 10-minute change, not a refactor.
2. **Source of truth for monthly metrics.** A sheet the team already maintains
   (fastest, human-validated, works today) versus live per-platform API pulls
   (no manual step, but gated on GBP approval and Meta/Ads OAuth). This is the
   single biggest architectural fork in the reporting half.
3. **AI copy tolerance.** Review gate by default — but is that permanent policy,
   or a training-wheels phase with auto-send for established clients later?
4. **Employee onboarding account provisioning.** Google Workspace admin API
   access requires domain-wide delegation. Is that something IT will grant, or
   should employee account creation stay a human step with Mise tracking it?
5. **Where this runs.** The demo targets Render's free tier. For production, is
   there existing infrastructure to deploy into, or should this stay on a managed
   host? A single small container is sufficient at RMG's volume.
6. **Telegram in production.** Alerting uses Telegram because it works for
   anyone cloning the repo with zero setup. If RMG would rather all internal
   notifications stay in Slack, that is a one-line config change — the notify
   adapter already has both drivers ([ADR-0007](adr/0007-open-source-stack.md)).
