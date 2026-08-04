# ADR-0001 — Workflows are declarative data, not code

**Status:** Accepted · **Date:** 2026-08-03

## Context

Client onboarding fires a different set of tasks depending on which services were
purchased. The naive implementation is a Python function with a branch per
service. It works, and it is what most internal automations look like after
a year.

The problem is who has to change it. RMG's service menu will change — a new
package, a renamed department, a different owner for reels. Every one of those is
a code change, a deploy, and a person who can read Python.

## Decision

Workflows are YAML files describing a step DAG. Steps declare their adapter,
action, dependencies, a `when:` condition, and templated inputs. The
orchestrator interprets them; it contains no knowledge of onboarding.

## Consequences

**Good.** Adding a service line is a reviewable YAML diff an account manager can
sanity-check. Employee onboarding costs one file rather than a second codebase —
which is what makes covering that section of the role description nearly free.
Workflow versions are pinned per run, so editing a workflow never mutates
in-flight executions.

**Bad.** A templating and condition-evaluation layer now exists, and it is
another thing that can be wrong. YAML errors surface at run time rather than
compile time.

**Mitigation.** Workflow definitions are validated at startup against a schema —
unknown adapters, unknown actions, dependency cycles, and references to
undefined steps all fail fast at boot rather than at step 7 of a client's
onboarding.

## Rejected alternative

**Make.com or n8n scenarios.** Genuinely the right answer for a lot of agency
automation, and worth saying so out loud: if RMG's need were only "form to
Monday board," a Make scenario would be faster to build and easier to hand over.

Rejected here for three reasons. Idempotency across retries and a durable audit
trail per attempt are difficult to build in either tool and central to this
project. Version control and code review on scenario changes are weak. And as a
work sample for a systems engineering role, "I configured a Make scenario" and
"I designed a workflow engine that handles the retry semantics Make papers over"
answer different questions — the second is the one the job posting asks.

The honest position: **both belong in a real agency stack.** Make for the long
tail of small integrations, a service like this for the workflows where a
duplicate or a silent failure has a client-visible cost.
