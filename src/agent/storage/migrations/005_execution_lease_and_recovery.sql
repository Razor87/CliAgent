ALTER TABLE tool_executions ADD COLUMN owner_instance_id TEXT;

ALTER TABLE tool_executions ADD COLUMN lease_expires_at TEXT;

ALTER TABLE tool_executions ADD COLUMN started_at TEXT;

ALTER TABLE tool_executions ADD COLUMN finished_at TEXT;

CREATE INDEX idx_tool_executions_logical_call
    ON tool_executions(conversation_id, logical_call_id);

ALTER TABLE tool_executions ADD COLUMN model_tool_call_id TEXT;

CREATE INDEX idx_tool_executions_model_tool_call
    ON tool_executions(conversation_id, model_tool_call_id);
