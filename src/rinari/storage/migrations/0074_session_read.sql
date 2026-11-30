-- «No leído» in the Engine (plan «Entornos», D13, 2026-11-30).
-- result_seq: the seq of the event that ended the conversation's last turn
-- with a result. read_seq: how far the owner read. It is unread while
-- result_seq > read_seq, and both only rise. read_at: when read_seq last
-- moved, so session.list changed_since sees a conversation read elsewhere.
ALTER TABLE sessions ADD COLUMN result_seq INTEGER NOT NULL DEFAULT 0;

ALTER TABLE sessions ADD COLUMN read_seq INTEGER NOT NULL DEFAULT 0;

ALTER TABLE sessions ADD COLUMN read_at TEXT;

-- What finished before this version counts as read, once.
UPDATE sessions SET
  result_seq = COALESCE((SELECT MAX(seq) FROM session_events e WHERE e.session_id = sessions.id), 0),
  read_seq = COALESCE((SELECT MAX(seq) FROM session_events e WHERE e.session_id = sessions.id), 0);
