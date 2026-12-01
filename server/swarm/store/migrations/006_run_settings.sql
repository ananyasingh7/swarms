-- ABOUTME: Per-run limits in effect when the run started: the Claude autocompact window and the
-- ABOUTME: chief's max_session_turns. NULL = the run had no such limit (or ran before this migration).
ALTER TABLE runs ADD COLUMN autocompact_window TEXT;   -- e.g. "100000", "auto", "off"
ALTER TABLE runs ADD COLUMN max_session_turns INT;     -- chief runs only
