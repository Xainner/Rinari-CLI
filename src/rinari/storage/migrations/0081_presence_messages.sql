-- «Rinari atiende tus mensajes» (plan 0.4.6 section 11.2).
-- presence_inbox.data_json: what an event carried that the row's columns do
-- not (for message.received, the inbox, the unread count and, from a
-- connector, what its tool returned).
-- presence_messages: the replies she proposed or sent. kind is proposal (for
-- the owner to approve) or sent (she sent it, on her own by a rule or after
-- the owner approved). status is pending (waiting for the owner), approved
-- (the owner said send, waiting for her turn), sending, sent, discarded or
-- failed. how is auto (a rule let her) or approved (the owner said send).
-- NOTE: no semicolons in comments (the runner splits on them).
ALTER TABLE presence_inbox ADD COLUMN data_json TEXT NOT NULL DEFAULT '{}';

CREATE TABLE IF NOT EXISTS presence_messages (
  id TEXT PRIMARY KEY,
  inbox_id TEXT NOT NULL,
  who TEXT NOT NULL,
  thread TEXT NOT NULL DEFAULT '',
  incoming TEXT NOT NULL DEFAULT '',
  text TEXT NOT NULL,
  kind TEXT NOT NULL,
  status TEXT NOT NULL,
  how TEXT,
  rule_id TEXT,
  action_id TEXT,
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_presence_messages_status ON presence_messages(status, created_at);
CREATE INDEX IF NOT EXISTS idx_presence_messages_who ON presence_messages(inbox_id, who, created_at);
