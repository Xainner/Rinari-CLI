-- Plan «Entornos» E6b (D21, R29): a conversation continued in another environment.
-- continued_from_json says where a conversation came from (environment, session, export)
-- and continued_to_json where it went on. Their own fields, not lineage_kind, which a
-- Presencia keeps (R29).
-- session_imports makes an import repeatable: the same conversation in the same state
-- (its environment, its id and its last message: import_key) gives the conversation
-- already made instead of a second one, whichever export carried it.
-- NOTE: no semicolons in comments (the runner splits on them).
ALTER TABLE sessions ADD COLUMN continued_from_json TEXT;
ALTER TABLE sessions ADD COLUMN continued_to_json TEXT;
CREATE TABLE IF NOT EXISTS session_imports (
  import_key TEXT PRIMARY KEY,
  export_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  imported_at TEXT NOT NULL
);
