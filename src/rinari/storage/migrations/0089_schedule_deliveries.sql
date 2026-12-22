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

-- The history of a short interval stays short and still says all that happened. times:
-- how many times in a row it was skipped for the same reason (one row, the last of
-- them) and since: when the first was for. missed: how many of the task's times had
-- passed with nothing open to run them. waits and waited_s: how often and how long it
-- waited for a permission. unseen: it ended in a problem the owner was not shown yet,
-- so it is not dropped. A run from before says none of it, but for one that was skipped
-- as missed: that one time was. Its unseen is NULL: whether the owner saw it is not
-- known, so it is not told as unseen, and if it was a problem it is not dropped.
ALTER TABLE scheduled_runs ADD COLUMN times INTEGER NOT NULL DEFAULT 1;
ALTER TABLE scheduled_runs ADD COLUMN since REAL;
ALTER TABLE scheduled_runs ADD COLUMN missed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE scheduled_runs ADD COLUMN waits INTEGER NOT NULL DEFAULT 0;
ALTER TABLE scheduled_runs ADD COLUMN waited_s REAL NOT NULL DEFAULT 0;
ALTER TABLE scheduled_runs ADD COLUMN unseen INTEGER;

UPDATE scheduled_runs SET missed = 1 WHERE status = 'skipped' AND reason = 'missed';
