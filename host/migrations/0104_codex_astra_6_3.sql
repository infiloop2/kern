-- Replace Astra 6.2 selections and start fresh provider sessions for migrated threads.

-- migrate:up
SET LOCAL search_path TO public;
ALTER TABLE thread_sessions DROP CONSTRAINT thread_sessions_options_check;

UPDATE thread_sessions SET model = 'gpt-6.3-astra', provider_session_id = NULL
WHERE agent_runtime IN ('codex', 'codex-2', 'codex-3') AND model = 'gpt-6.2-astra';
UPDATE web_apps SET agent_model = 'gpt-6.3-astra'
WHERE agent_runtime IN ('codex', 'codex-2', 'codex-3') AND agent_model = 'gpt-6.2-astra';
UPDATE schedules SET model = 'gpt-6.3-astra'
WHERE agent_runtime IN ('codex', 'codex-2', 'codex-3') AND model = 'gpt-6.2-astra';
UPDATE thread_recovery SET source_model = 'gpt-6.3-astra'
WHERE source_runtime IN ('codex', 'codex-2', 'codex-3') AND source_model = 'gpt-6.2-astra';

ALTER TABLE thread_sessions ADD CONSTRAINT thread_sessions_options_check CHECK (
    (
        agent_runtime IN ('codex', 'codex-2', 'codex-3')
        AND (
            (model IN ('gpt-6.2-sol', 'gpt-6.3-astra')
                AND effort IN ('high', 'max', 'ultra', 'high-fast', 'high-ultrafast'))
            OR (model = 'gpt-6-luna' AND effort IN ('high', 'max'))
        )
    )
    OR
    (
        agent_runtime = 'claude_code'
        AND model IN ('claude-opus-5-5', 'claude-fable-5-2', 'claude-sonnet-5-5')
        AND effort IN ('high', 'max', 'ultracode')
    )
    OR
    (
        agent_runtime IN ('grok', 'grok-2')
        AND model = 'grok-4.7'
        AND effort IN ('xhigh', 'high')
    )
    OR
    (
        agent_runtime = 'hermes'
        AND model IN ('deepseek.v3.2', 'qwen.qwen3-coder-next', 'us.moonshotai.kimi-k3.1', 'us.zai.glm-5.3', 'minimax.minimax-m2.5')
        AND effort = 'high'
    )
    OR (agent_runtime = 'script' AND model = 'bash' AND effort = 'fixed')
);
