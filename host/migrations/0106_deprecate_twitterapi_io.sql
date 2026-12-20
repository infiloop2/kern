-- migrate:up
-- Preserve configuration, activity and reported costs under normal retention.
DELETE FROM enabled_tools WHERE tool_id = 'twitterapi_io';
