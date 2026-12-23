-- Where each grant of a conversation came from, for a person to see it and take it back
-- (plan 0.4.6, permissions). source is owner (answered in that conversation), parent (a copy
-- of what its mother had when it was opened) or schedule (approved with the task it runs).
-- NULL is one from before that cannot be told. copied_from is the mother's grant a copy was
-- made from: taking that one back takes its copies too, never a grant the child got itself.
-- NOTE: no semicolons in comments (the runner splits on them).
ALTER TABLE session_approval_grants ADD COLUMN source TEXT;
ALTER TABLE session_approval_grants ADD COLUMN copied_from INTEGER;
CREATE INDEX IF NOT EXISTS idx_session_approval_grants_copied ON session_approval_grants(copied_from);
-- A copy kept the rule and the moment of the mother's grant, and was written after it.
UPDATE session_approval_grants SET copied_from = (
  SELECT MIN(mother.id) FROM session_approval_grants AS mother
  JOIN session_children AS child ON child.parent_session_id = mother.session_id
  WHERE child.child_session_id = session_approval_grants.session_id
    AND mother.id < session_approval_grants.id
    AND mother.capability = session_approval_grants.capability
    AND mother.rule_id IS session_approval_grants.rule_id
    AND mother.granted_at = session_approval_grants.granted_at
    AND mother.target IS session_approval_grants.target
);
-- Its folder may differ: the same one in the worktree of the child, or bound since on its own.
UPDATE session_approval_grants SET copied_from = (
  SELECT MIN(mother.id) FROM session_approval_grants AS mother
  JOIN session_children AS child ON child.parent_session_id = mother.session_id
  WHERE child.child_session_id = session_approval_grants.session_id
    AND mother.id < session_approval_grants.id
    AND mother.capability = session_approval_grants.capability
    AND mother.rule_id IS session_approval_grants.rule_id
    AND mother.granted_at = session_approval_grants.granted_at
) WHERE copied_from IS NULL;
UPDATE session_approval_grants SET source = 'parent' WHERE copied_from IS NOT NULL;
UPDATE session_approval_grants SET source = 'schedule'
WHERE source IS NULL AND project_id IS NULL
  AND session_id IN (SELECT id FROM sessions WHERE lineage_kind = 'schedule');
-- What is left was answered there, unless its mother was deleted (it may be a copy of hers).
UPDATE session_approval_grants SET source = 'owner'
WHERE source IS NULL AND NOT EXISTS (
  SELECT 1 FROM session_children AS child
  WHERE child.child_session_id = session_approval_grants.session_id
    AND child.parent_session_id NOT IN (SELECT id FROM sessions)
);
