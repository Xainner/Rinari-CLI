-- Plan 0.4.6 section 9.2 (Presencia with hands): a chat that Presencia watches
-- reports back to her when its turn ends, as a child does to its mother. The
-- report waits here until she reads it, also across a restart of the Engine.
-- turn_id is the turn being watched. With no turn_id, the first turn that ends
-- after since_turn_id is (a message queued behind a running turn).
-- An errand left from a conversation that is not an agent (Presencia) keeps it
-- in requester_session_id, so its delivery wakes that conversation.
-- NOTE: no semicolons in comments (the runner splits on them).
CREATE TABLE IF NOT EXISTS chat_watches (
  watcher_session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  turn_id TEXT,
  since_turn_id TEXT,
  state TEXT NOT NULL DEFAULT 'watching',
  report_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (watcher_session_id, session_id)
);

CREATE INDEX IF NOT EXISTS idx_chat_watches_session ON chat_watches(session_id, state);

ALTER TABLE agency_errands ADD COLUMN requester_session_id TEXT;
