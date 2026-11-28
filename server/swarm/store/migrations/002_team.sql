-- ABOUTME: Chief-directed delegation: tasks may name a tier instead of a role, carry a mode
-- ABOUTME: (work or research), and record why the chief routed them where it did.
ALTER TABLE tasks ALTER COLUMN role DROP NOT NULL;
ALTER TABLE tasks ADD COLUMN tier TEXT;
ALTER TABLE tasks ADD COLUMN mode TEXT NOT NULL DEFAULT 'work';
ALTER TABLE tasks ADD COLUMN why TEXT;
