-- Which changes need a copy in change-blobs (0.4.6). The copies are shared by
-- content, so deleting a conversation has to know, for each one its changes
-- refer to, whether another conversation's do as well. Without the index that
-- reads the whole table, diffs included, once per deletion.
-- NOTE: no semicolons in comments (the runner splits on them).
CREATE INDEX IF NOT EXISTS idx_turn_changed_files_copy
  ON turn_changed_files(before_blob_ref) WHERE before_blob_ref IS NOT NULL;
