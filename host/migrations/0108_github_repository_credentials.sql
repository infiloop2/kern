-- migrate:up
SET LOCAL search_path TO public;
-- Existing rows remain the default, including the original encrypted values.
ALTER TABLE github_credential DROP COLUMN singleton,
    ADD COLUMN scope TEXT NOT NULL DEFAULT '' PRIMARY KEY
    CHECK (scope = '' OR scope ~ '^[a-z0-9-]{1,39}/[a-z0-9._-]{1,100}$');

-- A scoped NULL shadows the default while its credential is unavailable.
ALTER TABLE proxy_github_token DROP COLUMN singleton,
    ADD COLUMN scope TEXT NOT NULL DEFAULT '' PRIMARY KEY,
    ALTER COLUMN token DROP NOT NULL,
    ADD CONSTRAINT github_default_has_token CHECK (scope <> '' OR token IS NOT NULL);
