-- Plan «Entornos» E6a (D16-D20): errands between environments.
-- errands_out lives in the Engine that asked. state is requested (sent to its host), running
-- (the host started it in the other environment), done, failed or interrupted. chain counts
-- the errands sent in a row without a message from the owner. reported says whether the
-- report already woke the conversation that asked. via_json is the window or chat of the
-- turn that asked, so the turn the report wakes answers there.
-- errands_in lives in the Engine that does it: one conversation per conversation that asks,
-- reused by its next errands. state is queued, running, done, failed or interrupted.
-- NOTE: no semicolons in comments (the runner splits on them).
CREATE TABLE IF NOT EXISTS errands_out (
  errand_id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  turn_id TEXT NOT NULL,
  environment_id TEXT NOT NULL,
  environment_name TEXT NOT NULL,
  instruction TEXT NOT NULL,
  owner_message TEXT,
  chain INTEGER NOT NULL DEFAULT 0,
  via_json TEXT,
  state TEXT NOT NULL DEFAULT 'requested',
  target_session_id TEXT,
  report_json TEXT,
  reported INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_errands_out_session ON errands_out(session_id, state);
CREATE TABLE IF NOT EXISTS errands_in (
  errand_id TEXT PRIMARY KEY,
  source_environment_id TEXT NOT NULL,
  source_environment_name TEXT NOT NULL,
  source_session_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  turn_id TEXT,
  state TEXT NOT NULL DEFAULT 'queued',
  report_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_errands_in_source ON errands_in(source_environment_id, source_session_id);
CREATE INDEX IF NOT EXISTS idx_errands_in_session ON errands_in(session_id);
