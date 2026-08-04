# ADR-0003 — SQLite and a polling worker, not Postgres and a broker

**Status:** Accepted · **Date:** 2026-08-03

## Context

The system needs durable orchestration state and background execution. The
reflexive architecture is Postgres plus Redis plus Celery — three services, a
broker, a result backend, and a deployment story.

Actual load: an agency onboarding a handful of clients a month and generating a
few dozen reports. Peak throughput is measured in **runs per day**.

## Decision

SQLite in WAL mode as the only datastore. A single in-process worker loop
claiming ready steps every 500 ms.

## Consequences

**Good.** `docker compose up` starts two containers and nothing else. No broker
to operate, no connection pool to tune, no "works on my machine because Redis was
already running." State is one file, so a support request can be answered by
copying the database and querying it. Step claiming is a single atomic `UPDATE`,
which is simpler to reason about than at-least-once delivery from a queue — and
correctness under retry is the property this project is actually about.

**Bad.** One writer. Horizontal scaling means a real database. A 500 ms poll adds
up to half a second of latency per step, which for a 90-second workflow is
irrelevant and for a low-latency system would not be.

**Mitigation / exit.** Data access goes through a thin repository layer, and the
schema uses no SQLite-specific features. Moving to Postgres is a connection
string and a `FOR UPDATE SKIP LOCKED` in the claim query — the migration is
bounded and known, which is the property that makes the simple choice safe now.

## Rejected alternatives

**Celery/RQ + Redis.** Adds two services and a whole class of failure modes
(lost tasks, visibility timeouts, result expiry) to solve a throughput problem
this system does not have. Would also make the reliability story harder to
demonstrate, since some retry semantics would live in the broker rather than in
inspectable application code.

**Cloud-native (SQS + Lambda).** Cheap and durable, but not clonable and runnable
by a reviewer in 60 seconds — which is a hard requirement here.
