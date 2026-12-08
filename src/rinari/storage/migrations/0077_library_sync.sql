-- Plan «Entornos» E7b (R6, R17, D24, D26, R5): the owner's library follows them to
-- every environment. The server's Engine is the hub: it keeps the canonical state
-- (scope 'hub') and assigns the revisions. Each environment keeps what it last saw of
-- each hub (scope = the hub's environment id), with the hash of its own copy, so what
-- it applied does not bounce back. A deleted piece keeps its row (deleted = 1): it is
-- never purged, so nothing comes back from an environment that was offline.
-- library_scopes holds, per scope, the last revision seen (a hub: its counter),
-- for the hub how many environments ever synced with it (first link, R17), and for
-- an environment the revision seen per kind of piece (kinds_json), so a kind an
-- updated Engine learns is fetched from the start. synced_at stays empty until the
-- first sync with that hub finished whole.
-- project_memory.origin_environment_json says where a shared project memory was
-- learned (R5): it is shown with it so a path of the PC is not taken for the server.
-- NOTE: no semicolons in comments (the runner splits on them).
CREATE TABLE IF NOT EXISTS library_items (
  scope TEXT NOT NULL,
  kind TEXT NOT NULL,
  key TEXT NOT NULL,
  hash TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 0,
  deleted INTEGER NOT NULL DEFAULT 0,
  origin_environment TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (scope, kind, key)
);
CREATE INDEX IF NOT EXISTS idx_library_items_revision ON library_items(scope, revision);
CREATE TABLE IF NOT EXISTS library_scopes (
  scope TEXT PRIMARY KEY,
  revision INTEGER NOT NULL DEFAULT 0,
  peers INTEGER NOT NULL DEFAULT 0,
  name TEXT,
  kinds_json TEXT,
  synced_at TEXT
);
ALTER TABLE project_memory ADD COLUMN origin_environment_json TEXT;
