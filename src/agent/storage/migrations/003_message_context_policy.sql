ALTER TABLE messages ADD COLUMN context_policy TEXT NOT NULL DEFAULT 'include';

ALTER TABLE messages ADD COLUMN truncated INTEGER NOT NULL DEFAULT 0;

ALTER TABLE messages ADD COLUMN turn_finish_reason TEXT;
