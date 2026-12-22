-- What is known of a saved model, apart from the model itself (0.4.6): where
-- the profile came from, what its provider's list says of it and how its last
-- real call went. One word, `availability`, said all of that at once and was
-- wrong as soon as two of them disagreed. It stays for older clients.
-- NOTE: no semicolons in comments (the runner splits on them).

-- origin: discovered, manual or estimated. NULL is a profile from before this
-- was kept: nobody noted where it came from, so it is not made up.
ALTER TABLE models ADD COLUMN origin TEXT;

-- listed: 1 while the provider's list names it, 0 once a whole list did not,
-- NULL while no list of the provider as it is set up now has settled it. Every
-- row starts there: an absence noted before may come from an answer that was
-- no list at all.
ALTER TABLE models ADD COLUMN listed INTEGER;
ALTER TABLE models ADD COLUMN listed_at TEXT;
ALTER TABLE models ADD COLUMN unlisted_at TEXT;

-- The last test or call that reached the provider: check_error is NULL when it
-- answered, else the kind of failure, never its text. answered_at is the last
-- time it answered.
ALTER TABLE models ADD COLUMN check_kind TEXT;
ALTER TABLE models ADD COLUMN check_at TEXT;
ALTER TABLE models ADD COLUMN check_error TEXT;
ALTER TABLE models ADD COLUMN answered_at TEXT;

-- The date of the last list that named a model was already kept with what that
-- list said of it.
UPDATE models
   SET listed_at = CASE WHEN json_valid(settings_json)
                        THEN json_extract(settings_json, '$.discovered_at') END;

-- One row per provider asked at least once. generation counts the changes of
-- destination, account or credential, to throw away an answer about another
-- setup. asked numbers the queries and applied is the last one that counted, so
-- a slow answer never replaces a newer one. The rest is about the setup in use:
-- checked_at is the last query, answered_at the last one that gave a list,
-- complete_at the last whole list, and error the kind of the last failure.
CREATE TABLE provider_catalogs (
  provider_id TEXT PRIMARY KEY REFERENCES providers(id) ON DELETE CASCADE,
  generation INTEGER NOT NULL DEFAULT 0,
  asked INTEGER NOT NULL DEFAULT 0,
  applied INTEGER NOT NULL DEFAULT 0,
  checked_at TEXT,
  answered_at TEXT,
  coverage TEXT,
  complete_at TEXT,
  error TEXT
);

-- Goes up with every change a client would show, so one can tell whether the
-- list of models it holds is old.
CREATE TABLE model_catalog_revision (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  revision INTEGER NOT NULL
);
INSERT INTO model_catalog_revision (id, revision) VALUES (1, 1);
