-- What the last test of a model found, one thing at a time (0.4.6): whether its
-- provider was reached, took the sign-in and lists it, and whether the model
-- answered and called a tool, each with why, and when that was. It is what was
-- seen, so it stays apart from what the provider announces (settings_json).
-- NULL: it was never tested, or its provider was set up another way since.
-- NOTE: no semicolons in comments (the runner splits on them).
ALTER TABLE models ADD COLUMN last_test_json TEXT;
