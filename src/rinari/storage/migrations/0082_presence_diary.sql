-- The diary (plan 0.4.6 section 11.1). presence_diary keeps one entry per past
-- day once it has been read, so the day outlives the chats it names.
-- entry_json is what that day's conversations recorded (rinari/application/diary.py).
-- The index lets a day be read without walking every conversation.
-- NOTE: no semicolons in comments (the runner splits on them).
CREATE TABLE IF NOT EXISTS presence_diary (
  day TEXT PRIMARY KEY,
  entry_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_session_events_day ON session_events(type, created_at);
