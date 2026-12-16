-- Voice conversation (idea-conversacion.md): calls, what was said and what
-- was delegated. Text only: SDP, keys and audio never enter these tables.
-- conversation_calls: one call with a chat, with its layer, model, voice, usage and
-- cost. state is connecting, active, closing, closed, error or interrupted.
-- conversation_fragments: transcript pieces of the owner (user) and of the voice
-- (assistant). operation_id marks what went into a delegation.
-- context_message_id marks talk already written into the chat as messages.
-- conversation_delegations: each delegation of the voice layer and the turn or
-- steer it became.
-- New names (conversation_*): a home that ran the September voice branch
-- (0035..0037, superseded) may still hold voice_* tables with another shape,
-- and those are left as they are.
-- NOTE: no semicolons in comments (the runner splits on them).
CREATE TABLE IF NOT EXISTS conversation_calls (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  request_id TEXT NOT NULL UNIQUE,
  state TEXT NOT NULL,
  layer TEXT NOT NULL,
  model TEXT NOT NULL,
  voice_json TEXT NOT NULL DEFAULT 'null',
  provider_id TEXT NOT NULL,
  remote_id TEXT,
  brain_model_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  ended_at TEXT,
  detail TEXT,
  usage_json TEXT NOT NULL DEFAULT '{}',
  cost_usd REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS voice_calls_session ON conversation_calls(session_id, created_at);
CREATE INDEX IF NOT EXISTS voice_calls_created ON conversation_calls(created_at);
CREATE TABLE IF NOT EXISTS conversation_fragments (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL UNIQUE,
  call_id TEXT NOT NULL REFERENCES conversation_calls(id) ON DELETE CASCADE,
  remote_event_id TEXT NOT NULL,
  speaker TEXT NOT NULL CHECK(speaker IN ('user', 'assistant')),
  text TEXT NOT NULL,
  start_ms REAL,
  end_ms REAL,
  operation_id TEXT,
  context_message_id TEXT,
  created_at TEXT NOT NULL,
  UNIQUE(call_id, remote_event_id)
);
CREATE INDEX IF NOT EXISTS voice_fragments_call ON conversation_fragments(call_id, seq);
CREATE INDEX IF NOT EXISTS voice_fragments_context ON conversation_fragments(context_message_id);
CREATE TABLE IF NOT EXISTS conversation_delegations (
  call_id TEXT NOT NULL REFERENCES conversation_calls(id) ON DELETE CASCADE,
  remote_id TEXT NOT NULL,
  operation_id TEXT NOT NULL UNIQUE,
  through_seq INTEGER NOT NULL,
  state TEXT NOT NULL,
  turn_id TEXT,
  steer_id TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY(call_id, remote_id)
);
