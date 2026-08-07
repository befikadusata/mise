# ADR-0010 — The form bridge is a route, not a second runtime

**Status:** Accepted · **Date:** 2026-08-07

## Context

`/webhooks/intake` requires an `X-Mise-Signature` over the raw body and a
canonical payload: `services` as a list of slugs, `client_name` at the top
level. Nothing a form vendor sends looks like that.

Typeform signs with its own scheme — base64 rather than hex, no timestamp — and
posts a nested `form_response` whose answers are keyed by field ID and typed by
answer kind. Google Forms has no native webhook at all. And both send what the
respondent *saw*: `"Social Media Management"`, not `social_media_management`.

So something has to sit between the form and the intake endpoint. Until now that
something was `scripts/send_intake.py`, which is a demo script, and the README
was honest that a real deployment needed a Make or n8n scenario for this one hop
([ADR-0001](0001-workflows-as-data.md) says as much).

## Decision

The bridge is a route in this service: `POST /forms/{provider}/{workflow}`
(`app/forms.py`), with the field and option mapping in
`config/form_mappings.yaml`.

Each provider is verified with the strongest scheme it can actually produce.
Typeform gets its own base64 HMAC verifier and its own secret. Google Forms
arrives via Apps Script, which has `Utilities.computeHmacSha256Signature` — so
it computes the signature `/webhooks/intake` already expects and reuses that
verifier rather than getting a weaker bearer token.

Mapping is data, for the same reason workflows are: which question feeds
`services` changes whenever marketing rewords the form, and that should not be a
deploy. Mappings are validated at boot against each workflow's required inputs.

## Consequences

**Good.** One deploy, one secret store, one place where a submission can be
traced from vendor payload to run. The mapping file is a reviewable diff an
account manager can sanity-check — the same property that makes ADR-0001 worth
its interpretation layer. A form submission gets the retry, idempotency, audit
trail and replay that everything else in the system gets, rather than a
scenario's private notion of failure.

**Bad.** Two signature schemes now exist in one codebase, and the Typeform one
is weaker than ours: no timestamp header means no skew window, so a captured
delivery stays replayable forever. The mitigation is the event key — a replayed
delivery produces a `duplicate`, not a second onboarding — but it is a
mitigation, not a fix, and it is Typeform's design rather than a choice made
here.

Google Forms also now depends on a script the agency maintains inside its own
Google account. That is real operational surface this service cannot see, and if
someone edits it badly the first symptom is a 401.

**The unmapped-option decision is the sharp one.** An option that reaches intake
with no entry in the `choices` table is a 400, not a dropped value. That means a
new service line added to the form before the mapping loses submissions until
someone adds a line of YAML — Typeform holds the response and can resend it, but
until then those clients are not onboarded.

Rejected the alternative deliberately: silently dropping the unknown service
means the client bought something, no task was ever created, nobody is paged,
and the first person to notice is the client. A loud failure the vendor's
delivery log shows beats a quiet one nothing shows. This is the same argument as
recording `skipped` steps as rows.

## Rejected alternatives

**A Make or n8n scenario for the hop.** The honest option, and cheap — it is one
HTTP module. Rejected because it buys a second runtime, a second copy of the
webhook secret, and a second place to look when a submission does not appear,
in exchange for saving roughly 200 lines. The judgement in ADR-0001 has not
changed: Make earns its place on the long tail of small integrations, and this
hop stopped being one the moment it needed option translation whose failure mode
is a half-onboarded client.

**A serverless function.** Same trade with worse ergonomics: the mapping table
would live somewhere the workflow YAML is not, and drift between the two is
exactly the failure this design removes.

**A bearer token for Google Forms.** Less code. Rejected because a token in a
header authenticates the sender and a signature authenticates the *bytes*, and
Apps Script can do the stronger one for free.
