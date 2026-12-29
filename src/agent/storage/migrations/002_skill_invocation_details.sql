ALTER TABLE skill_invocations ADD COLUMN script_path TEXT;

ALTER TABLE skill_invocations ADD COLUMN status TEXT NOT NULL DEFAULT 'succeeded';
