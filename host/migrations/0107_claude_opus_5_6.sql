-- Start fresh provider sessions for threads moving to Opus 5.6.

-- migrate:up
SET LOCAL search_path TO public;
ALTER TABLE thread_sessions DROP CONSTRAINT thread_sessions_options_check;

UPDATE thread_sessions SET model = 'claude-opus-5-6', provider_session_id = NULL
WHERE agent_runtime = 'claude_code' AND model = 'claude-opus-5-5';
UPDATE web_apps SET agent_model = 'claude-opus-5-6'
WHERE agent_runtime = 'claude_code' AND agent_model = 'claude-opus-5-5';
UPDATE schedules SET model = 'claude-opus-5-6'
WHERE agent_runtime = 'claude_code' AND model = 'claude-opus-5-5';
UPDATE thread_recovery SET source_model = 'claude-opus-5-6'
WHERE source_runtime = 'claude_code' AND source_model = 'claude-opus-5-5';

ALTER TABLE thread_sessions ADD CONSTRAINT thread_sessions_options_check CHECK (
    (
        agent_runtime IN ('codex', 'codex-2', 'codex-3')
        AND (
            (model IN ('gpt-6.2-sol', 'gpt-6.3-astra')
                AND effort IN ('high', 'max', 'ultra', 'high-fast', 'high-ultrafast'))
            OR (model = 'gpt-6.3-astra' AND effort = 'persistent')
            OR (model = 'gpt-6-luna' AND effort IN ('high', 'max'))
        )
    )
    OR
    (
        agent_runtime = 'claude_code'
        AND model IN ('claude-opus-5-6', 'claude-fable-5-2', 'claude-sonnet-5-5')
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
