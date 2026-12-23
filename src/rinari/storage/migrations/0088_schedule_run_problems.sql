-- A scheduled run says whether its end is something the owner has to hear of
-- when a task tells only problems (0.4.6). Its status was not enough: a rule
-- whose result could not be delivered is «completed», and nobody was told.
-- Runs from before keep their status and get what it already said: a failure,
-- a run that could not get done, a result that never reached its office
-- (posted there without waking somebody is not that).
-- NOTE: no semicolons in comments (the runner splits on them).
ALTER TABLE scheduled_runs ADD COLUMN problem INTEGER NOT NULL DEFAULT 0;

UPDATE scheduled_runs
   SET problem = 1
 WHERE status IN ('failed', 'blocked')
    OR (
        status = 'completed'
        AND reason LIKE 'not delivered: %'
        AND reason NOT LIKE 'not delivered: posted, but not woken: %'
    );

-- A task without a next date never runs by itself. A cron for a day that does
-- not exist (31 February) was saved as on and stayed so: it is off, and what
-- reads it says why.
UPDATE scheduled_tasks SET enabled = 0 WHERE enabled = 1 AND next_run_at IS NULL;
