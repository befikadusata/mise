# ADR-0004 — Idempotency is built, not borrowed

**Status:** Accepted · **Date:** 2026-08-03

## Context

Retries are the normal operating mode of a webhook system: form providers retry
on timeout, workers crash and resume, humans click replay.

Well-behaved APIs accept an `Idempotency-Key` header and guarantee that a
repeated request with the same key returns the original result instead of
performing the action twice. Stripe does this. The three write APIs this system
depends on do not:

| API | Idempotency support |
|---|---|
| Monday.com `create_item` | **None documented.** Retry creates a duplicate item |
| Google Drive `files.create` | **None.** Duplicate folder names in one parent are legal |
| Slack `conversations.create` | Partial — returns `name_taken`, which is usable |

So a retry that should be a no-op instead creates a second Monday board on a
client's account.

## Decision

Idempotency is implemented at the application level, in three layers:

1. **Run dedupe** — UNIQUE index on `runs.event_key`; duplicate webhook
   deliveries collapse to one run, enforced by the database.
2. **Step ledger** — `remote_refs` maps a deterministic
   `sha256(run_id, step_key, canonical_inputs)` to the vendor ID it created.
   A ledger hit skips the vendor call entirely.
3. **Search-before-create** — create-type actions query for an existing object by
   natural key first, covering the window where a vendor call succeeded but the
   ledger write didn't commit.

## Consequences

**Good.** "Zero duplicate remote objects across all retries" becomes a testable
guarantee rather than an aspiration, and `make prove-idempotency` tests it.
Replay becomes safe, which is what makes the dead-letter queue useful rather than
decorative — an unsafe replay button is one nobody dares press.

**Bad.** One extra read per create-type step. Every new adapter action must
declare its natural key or explicitly opt out — a real ongoing tax on
contributors.

**Mitigation.** The adapter base class requires create-type actions to implement
`find_existing()`. Opting out is possible but must be explicit and commented.
Making the safe path the default and the unsafe path the one you have to justify
is the whole trick.

## Note

If a vendor later ships real idempotency keys, layers 2 and 3 for that adapter
become redundant and should be deleted rather than kept "just in case." Defensive
code that no longer defends anything is just code.
