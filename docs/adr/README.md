# Architecture Decision Records

Decisions worth writing down — the ones where a reasonable engineer would have
chosen differently, and where the reasoning matters more than the outcome.

| ADR | Decision | The trade |
|---|---|---|
| [0001](0001-workflows-as-data.md) | Workflows are declarative YAML, not code | Interpretation layer, in exchange for non-engineers being able to change the service list. Includes why not Make/n8n |
| [0002](0002-adapter-seam.md) | Mock/real switch is the HTTP base URL | A mock server to maintain, in exchange for testing the production code path |
| [0003](0003-sqlite-and-polling-worker.md) | SQLite + polling worker, no broker | One writer and 500 ms latency, in exchange for a two-container system |
| [0004](0004-application-level-idempotency.md) | Idempotency is built, not borrowed | One extra read per create, in exchange for a testable zero-duplicates guarantee |
| [0005](0005-human-review-gate.md) | AI client-facing copy passes a human first | 5 min/client/month, in exchange for no fabricated metric ever reaching a client |
| [0006](0006-defer-live-metric-apis.md) | v1 metrics come from a validated store, not live APIs | A manual entry step, in exchange for not blocking on Google's approval queue |
| [0007](0007-open-source-stack.md) | Zero-cost stack — no paid dependency; Groq/Ollama for LLM, Telegram alerts + Slack provisioning | Free-tier shelf life, queued rather than parallel report generation, and slightly more editing of open-weight prose — in exchange for a project that costs nothing to build, run, or host |
| [0008](0008-hosted-demo-shape.md) | Hosted demo is one container, and degrades to an offline drafter in the open | A publicly reachable failure-injection endpoint and flat fallback prose, in exchange for a link that cannot be broken by a quota and still runs every demo |
| [0009](0009-documents-and-scheduled-steps.md) | Document reminders are scheduled steps; uploaded files live in Drive, not here | A fourth run status and reminders that are recorded rather than emailed, in exchange for a chase sequence that retries, alerts and replays like everything else |
| [0010](0010-form-intake-bridge.md) | The form→webhook bridge is a route here, not a Make/n8n scenario | A second signature scheme and submissions rejected on an unmapped option, in exchange for no second runtime and one place a submission is traceable |

## Format

Context → Decision → Consequences (good *and* bad) → Rejected alternatives.

The consequences section names the downside explicitly. An ADR that only lists
benefits isn't recording a decision; it's writing a press release.
