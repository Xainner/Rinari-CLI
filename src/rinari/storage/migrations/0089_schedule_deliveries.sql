-- What a scheduled run did, and where its result got to, each said on its own (0.4.6).
-- «completed» meant both: a report that was made and that nobody received looked
-- done, and the only way to send it again was to make it again.
-- NOTE: no semicolons in comments (the runner splits on them).

-- What the run went through (its phases), the files its turn left, what the Engine
-- checked and what its answer says is still open. NULL in a run from before: it
-- did not write that down, and is never told as if it had.
ALTER TABLE scheduled_runs ADD COLUMN record_json TEXT;

-- The whole result of a run when its row only keeps a part (summary), or when it has
-- to go somewhere: sending it again takes it from here and runs nothing.
CREATE TABLE scheduled_results (
    run_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    text TEXT NOT NULL,
    cut INTEGER NOT NULL DEFAULT 0
);

-- One row for each destination of a run: a team's office, a teammate, a connector.
-- status: pending (not tried yet, or being tried), delivered, failed, unknown (it
-- went out and no answer came back: it may be there).
CREATE TABLE scheduled_deliveries (
    run_id TEXT NOT NULL,
    destination TEXT NOT NULL,
    task_id TEXT NOT NULL,
    target_json TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    receipt TEXT,
    created_at REAL NOT NULL,
    attempted_at REAL,
    delivered_at REAL,
    PRIMARY KEY (run_id, destination)
);

CREATE INDEX idx_scheduled_deliveries_task ON scheduled_deliveries(task_id, status);

-- A task whose runs go on from the last one: each is given, as data, what the last
-- that went well made. Off for every task there was.
ALTER TABLE scheduled_tasks ADD COLUMN use_last_result INTEGER NOT NULL DEFAULT 0;
