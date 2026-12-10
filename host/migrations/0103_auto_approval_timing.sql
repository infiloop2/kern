-- migrate:up
SET LOCAL search_path TO public;
ALTER TABLE auto_approval_policies ADD COLUMN timing TEXT NOT NULL DEFAULT 'scheduled'
    CHECK (timing IN ('immediate', 'scheduled'));
UPDATE auto_approval_policies SET timing = 'immediate' WHERE tool_id = 'github' AND action_id = 'push';
