-- Mise orchestration schema. See docs/03-data-model.md.
--
-- Every table here holds *orchestration* state. Business state lives in
-- Monday/Drive/Slack; this database only records what we asked them to do and
-- what they said back.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

-- ---------------------------------------------------------------- orchestration

CREATE TABLE IF NOT EXISTS runs (
    id                TEXT PRIMARY KEY,
    workflow          TEXT NOT NULL,
    workflow_version  INTEGER NOT NULL,
    event_key         TEXT NOT NULL UNIQUE,   -- the webhook dedupe guarantee
    status            TEXT NOT NULL DEFAULT 'pending',
    payload_json      TEXT NOT NULL,
    subject_ref       TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    completed_at      TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_status  ON runs (status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_subject ON runs (subject_ref);

CREATE TABLE IF NOT EXISTS steps (
    id               TEXT PRIMARY KEY,
    run_id           TEXT NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
    step_key         TEXT NOT NULL,
    position         INTEGER NOT NULL,        -- declaration order, for display
    adapter          TEXT NOT NULL,
    action           TEXT NOT NULL,
    depends_on_json  TEXT NOT NULL DEFAULT '[]',
    when_expr        TEXT,
    status           TEXT NOT NULL DEFAULT 'pending',
    idempotency_key  TEXT,
    inputs_json      TEXT,
    output_json      TEXT,
    error_class      TEXT,
    error_message    TEXT,
    attempt          INTEGER NOT NULL DEFAULT 0,
    max_attempts     INTEGER NOT NULL DEFAULT 5,
    -- A vendor rate limit is not the step's fault, so it does not consume an
    -- attempt. It still needs its own ceiling, or a permanently throttled
    -- account produces a step that defers forever and alerts nobody.
    rate_limit_deferrals INTEGER NOT NULL DEFAULT 0,
    next_attempt_at  TEXT,
    claimed_by       TEXT,
    claimed_at       TEXT,
    started_at       TEXT,
    completed_at     TEXT,
    UNIQUE (run_id, step_key)
);

-- The claim query's only access path.
CREATE INDEX IF NOT EXISTS idx_steps_claimable ON steps (status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_steps_run       ON steps (run_id, position);

CREATE TABLE IF NOT EXISTS step_attempts (
    id               TEXT PRIMARY KEY,
    step_id          TEXT NOT NULL REFERENCES steps (id) ON DELETE CASCADE,
    attempt_no       INTEGER NOT NULL,
    request_json     TEXT,                    -- redacted on write
    response_status  INTEGER,
    response_json    TEXT,                    -- truncated at 16 KB
    error_class      TEXT,
    error_message    TEXT,
    latency_ms       INTEGER,
    created_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_attempts_step ON step_attempts (step_id, attempt_no);

-- ------------------------------------------------------------------- ledger

-- The single most important table in the system: it is what turns Monday's
-- absent idempotency guarantee into one we provide ourselves.
CREATE TABLE IF NOT EXISTS remote_refs (
    idempotency_key  TEXT PRIMARY KEY,
    adapter          TEXT NOT NULL,
    resource_type    TEXT NOT NULL,
    remote_id        TEXT NOT NULL,
    -- The adapter's full result, not just the remote id. A replayed step has to
    -- hand its dependents the same output the original call produced —
    -- `steps.drive_folder.output.subfolders` is templated by later steps, and a
    -- short-circuit that returned only an id would break them.
    output_json      TEXT,
    created_at       TEXT NOT NULL
);

-- --------------------------------------------------------------- documents

-- pending -> received -> verified, with `rejected` looping back to outstanding.
-- `rejected` is not a terminal state: a W-4 signed in the wrong place is still
-- a document we need, so it goes back on the chase list rather than out of it.
CREATE TABLE IF NOT EXISTS documents (
    id                 TEXT PRIMARY KEY,
    run_id             TEXT NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
    kind               TEXT NOT NULL,
    label              TEXT NOT NULL,
    required           INTEGER NOT NULL DEFAULT 1,
    -- pending | received | verified | rejected
    status             TEXT NOT NULL DEFAULT 'pending',
    -- Drive's file ID and link. The bytes are never stored here: Mise holds the
    -- reference, Drive holds the file (docs/adr/0009-documents-and-scheduled-steps.md).
    file_ref           TEXT,
    file_name          TEXT,
    file_url           TEXT,
    verification_json  TEXT,                  -- advisory only, never auto-approves
    reminders_sent     INTEGER NOT NULL DEFAULT 0,
    reminded_at        TEXT,
    -- Why a reviewer sent it back. Shown to the client on the tracker, because
    -- "rejected" with no reason produces the same wrong document twice.
    review_note        TEXT,
    received_at        TEXT,
    verified_at        TEXT,
    verified_by        TEXT,                  -- never 'system'
    created_at         TEXT NOT NULL,
    UNIQUE (run_id, kind)
);

-- --------------------------------------------------------------- reporting

CREATE TABLE IF NOT EXISTS client_metrics (
    id            TEXT PRIMARY KEY,
    client_id     TEXT NOT NULL,
    -- Denormalised deliberately. Metrics arrive as rows from a sheet the team
    -- already maintains, and Mise does not own a client master record — Monday
    -- does (open question 2 in docs/01-problem-and-scope.md). Inventing a
    -- `clients` table here would create a second source of truth for the client
    -- list, which is worse than carrying the name on the row.
    client_name   TEXT,
    period        TEXT NOT NULL,              -- '2026-07'
    metric_key    TEXT NOT NULL,
    value         REAL NOT NULL,
    unit          TEXT,
    source        TEXT NOT NULL,              -- manual | sheet | gbp_api | meta_api
    validated_by  TEXT,                       -- the human gate before the model
    validated_at  TEXT,
    created_at    TEXT NOT NULL,
    UNIQUE (client_id, period, metric_key)
);

-- One report per client per period. Everything needed to reproduce a draft is
-- on the row: prompt_version + driver + model + input_metrics_json. "Why does
-- this recap say that" has to stay answerable months later, when the prompt
-- template has moved on and the model has been swapped.
CREATE TABLE IF NOT EXISTS reports (
    id                  TEXT PRIMARY KEY,
    client_id           TEXT NOT NULL,
    client_name         TEXT,
    period              TEXT NOT NULL,
    -- blocked | needs_review | flagged | approved | rejected
    status              TEXT NOT NULL DEFAULT 'draft',
    run_id              TEXT,                 -- the run that generated it
    prompt_version      TEXT,
    driver              TEXT,                 -- mock | ollama | openai_compatible | offline_drafter
    model               TEXT,
    -- Set only when `driver` is offline_drafter: why the real one didn't run.
    -- Stored rather than logged, because the reviewer reading the draft is the
    -- person who needs to know it wasn't written by a model.
    fallback_reason     TEXT,
    input_metrics_json  TEXT,
    output_text         TEXT,
    edited_text         TEXT,
    validation_json     TEXT,
    reviewed_by         TEXT,
    reviewed_at         TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT,
    UNIQUE (client_id, period)
);

CREATE INDEX IF NOT EXISTS idx_reports_status ON reports (status, created_at DESC);

-- -------------------------------------------------------------- operations

CREATE TABLE IF NOT EXISTS dead_letters (
    id            TEXT PRIMARY KEY,
    run_id        TEXT NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
    step_id       TEXT NOT NULL REFERENCES steps (id) ON DELETE CASCADE,
    reason        TEXT NOT NULL,
    payload_json  TEXT NOT NULL,              -- everything needed to replay
    created_at    TEXT NOT NULL,
    resolved_at   TEXT,
    resolved_by   TEXT,
    resolution    TEXT                        -- replayed | manual | wont_fix
);

CREATE INDEX IF NOT EXISTS idx_dlq_open ON dead_letters (resolved_at, created_at DESC);

CREATE TABLE IF NOT EXISTS rate_budget (
    adapter            TEXT NOT NULL,
    window_start       TEXT NOT NULL,
    calls              INTEGER NOT NULL DEFAULT 0,
    complexity_points  INTEGER NOT NULL DEFAULT 0,
    tokens             INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (adapter, window_start)
);
