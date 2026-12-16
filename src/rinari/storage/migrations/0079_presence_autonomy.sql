-- Presencia autonomy (idea-presencia.md section 5, phase 4).
-- presence_orders: the owner's standing orders. An order wakes her when an
-- event of its categories comes in with all its words. Timed work stays a
-- scheduled task in her conversation.
-- presence_inbox: the events she keeps, also across a restart. attention is
-- now, later or log. status is new (not looked at yet), matched (an order wants
-- her, waiting for her to be free), woke (a turn of hers took it), filed (kept
-- for the owner) or seen (the owner saw it).
-- presence_actions: what she did on her own («Hice sola»), with what woke her,
-- the cost of the turn and what can be undone (undo_json).
-- NOTE: no semicolons in comments (the runner splits on them).
CREATE TABLE IF NOT EXISTS presence_orders (
  id TEXT PRIMARY KEY,
  text TEXT NOT NULL,
  trigger TEXT NOT NULL,
  categories_json TEXT NOT NULL DEFAULT '[]',
  words_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'active',
  fired_count INTEGER NOT NULL DEFAULT 0,
  last_fired_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS presence_inbox (
  id TEXT PRIMARY KEY,
  event TEXT NOT NULL,
  category TEXT NOT NULL,
  session_id TEXT,
  title TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  attention TEXT NOT NULL DEFAULT 'log',
  status TEXT NOT NULL DEFAULT 'new',
  order_id TEXT,
  action_id TEXT,
  repeats INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_presence_inbox_status ON presence_inbox(status, created_at);

CREATE TABLE IF NOT EXISTS presence_actions (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  turn_id TEXT,
  trigger TEXT NOT NULL,
  order_id TEXT,
  reason TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL DEFAULT '',
  attention TEXT NOT NULL DEFAULT 'later',
  status TEXT NOT NULL DEFAULT 'running',
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL,
  undo_json TEXT NOT NULL DEFAULT '[]',
  started_at TEXT NOT NULL,
  ended_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_presence_actions_started ON presence_actions(started_at);
