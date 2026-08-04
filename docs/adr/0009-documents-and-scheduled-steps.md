# ADR-0009 — Reminders are steps, and Mise never holds the file

**Status:** Accepted · **Date:** 2026-08-04

## Context

Both onboarding workflows end the same way: a checklist of things the client or
the new hire has to send us, and a chase sequence at **D+2, D+5 and D+9**
([01](../01-problem-and-scope.md)). Building it raises three questions that look
like plumbing and are not.

**What runs the schedule?** Nothing in Mise fires on a clock. The worker claims
steps that are ready; there is no cron, no scheduler, no APScheduler, and one of
the reasons the system is comprehensible is that there is exactly one loop.

**Where do the bytes go?** A client uploads a signed PDF. Mise runs on a free
web service with no persistent disk ([ADR-0008](0008-hosted-demo-shape.md)), so
"write it to `./uploads`" is a file that disappears on the next deploy. It is
also the wrong instinct even with a disk: the agency's documents live in Drive
already.

**Who decides a document is acceptable?** The checklist could mark a document
done the moment a file arrives. That is not the same thing as the document being
right, and the difference is a W-4 signed on the wrong line.

## Decision

**A reminder is a workflow step with a start time.** Steps gain
`after_days:`, which sets `next_attempt_at` at intake, and the existing claim
query does the rest. Three declarations in the YAML file, no new machinery:

```yaml
  - id: remind_documents_d5
    adapter: documents
    action: send_reminder
    depends_on: [request_documents]
    after_days: 5
    internal: true
```

Because it is an ordinary step it inherits everything ordinary steps have:
retry with backoff, dead-lettering, alerting, the attempt inspector, and replay.
A scheduler would have needed every one of those written again, and would have
been a second place where work is executed.

The step decides *at run time* whether to send anything. `when:` is evaluated at
intake ([ADR-0001](0001-workflows-as-data.md)) and therefore cannot know what
arrived on day three, so the adapter reads the outstanding list itself and
returns `sent: false` with a reason when there is nothing to chase. **The
reminder that was not sent is recorded**, which is the version of this feature
an account manager can actually be asked about.

`SCHEDULE_DAY_SECONDS` scales what a day is worth. The local stack and the
hosted demo set it to `1`, so the nine-day sequence plays out in nine seconds.
The schedule stays the production one; only the clock moves.

`internal: true` keeps chase steps off the client-facing tracker — display-only,
like `label:`.

**Runs waiting on a date get their own status.** A client onboarding whose nine
provisioning steps are green and whose three reminders are days away is not
`running`, and it is certainly not `succeeded`. It is `waiting`. Nine days of a
run reading `running` teaches an operator to discount the word, which costs them
the runs that really are stuck.

**Files go to Drive; Mise stores the reference.** The upload endpoint streams
the file straight to the run's Drive folder through the `drive` adapter — same
seam, same classification, same audit recording as any other vendor call — and
writes back only `file_ref`, `file_name` and `file_url`.

**The upload is synchronous, not a run step.** Everything else in Mise is
queued, deliberately. This is not, because the recovery for a failed upload is
the person who is standing in front of the page right now re-picking the file. A
queued upload would report its failure to an operator ten minutes later, to a
client who has closed the tab.

**`pending → received → verified`, with `rejected` looping back.** A rejected
document returns to the outstanding list and the chase picks it up again, and
the reviewer's reason is shown to the client — "rejected" with no reason
produces the same wrong document twice. Verifying requires a person's name;
`verified_by` is never `system` ([03](../03-data-model.md#documents)).

## Consequences

**Good**

- Three lines of YAML per reminder, and reminders are as debuggable as
  provisioning: the run page shows what was sent, to whom, and what was still
  outstanding when it went.
- The no-op path is auditable. "Did we chase them on day 5?" — "No, they had
  already sent everything," with a row to prove it.
- The day-9 escalation goes to the operator channel through the existing
  alerting, so the last reminder is a real notification and not a record of an
  email nobody sends.
- A restart loses nothing: the schedule is a timestamp in SQLite, not a timer in
  a process.
- The hosted demo can show the whole sequence in under a minute without a
  second, shorter, demo-only schedule to keep in sync with the real one.

**Bad, and named as such**

- **Reminders are recorded, not delivered.** Like the welcome sequence, the
  `documents` adapter writes the chase to Mise's own database and no ESP sends
  it — v1 does not take on an email provider ([01](../01-problem-and-scope.md)).
  The day-9 escalation *is* delivered, so exactly one of the four messages in
  the sequence leaves the building. The other three are honest state, and a
  deployment that wants them sent needs an ESP adapter.
- **A day is polled, not fired.** With `SCHEDULE_DAY_SECONDS=86400` a reminder
  runs within one poll interval of its time, which is fine, and the mechanism
  would not survive being asked for second-precision scheduling.
- **`waiting` is a fourth run status** that every status filter, tile and
  template now has to know about. The claim query did not know about it at
  first, which stranded reminders silently — caught by watching a real run, and
  now covered by a test named after the bug.
- **The upload endpoint is unauthenticated**, like the tracker it posts from.
  Anyone with the run URL can upload to that run. A real deployment sends a
  signed link in the welcome email; this one does not, and that is the honest
  limit of a demo with no accounts
  ([01 — out of scope](../01-problem-and-scope.md#explicitly-out-of-scope)).
- **`python-multipart` is a new dependency.** A file input has no urlencoded
  equivalent.

## Rejected alternatives

**A scheduler (cron, APScheduler, Celery beat).** A second executor with its own
failure modes, its own retry story, and no attempt inspector — for a feature
whose entire requirement is "run this step later". The steps table already
stores "when may this run".

**A `documents` table sweep in the worker loop.** Cheaper than a scheduler and
still wrong: the chase would happen outside any run, so it would not appear in
the run's timeline, would not replay with it, and would need its own alerting.
Work that is part of an onboarding belongs to that onboarding.

**Reminders as ordinary steps with a `sleep`.** A step that blocks for two days
holds a worker slot and dies with the process.

**Storing uploads on local disk.** Free hosting has no disk that survives a
restart, and a second copy of a client's signed agreement is a second thing to
secure, back up, and eventually leak. Drive is where these files already live.

**Marking a document `verified` on arrival.** Then the checklist measures
whether a file was uploaded, not whether the paperwork is right, and the first
person to find out about the unsigned page 2 is an accountant.

**Skipping the reminder step when nothing is outstanding.** `skipped` is
reserved for `when:` conditions decided at intake, and reusing it here would
lose the distinction between "the client did not buy ads" and "the client had
already sent everything by day 5". The second is a fact worth keeping.
