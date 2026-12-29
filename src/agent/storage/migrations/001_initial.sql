CREATE TABLE conversations (
    conversation_id TEXT PRIMARY KEY,
    title TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE messages (
    message_id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    sequence_no INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT,
    reasoning_content TEXT,
    tool_calls_json TEXT,
    tool_call_id TEXT,
    name TEXT,
    provider_metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE(conversation_id, sequence_no),
    FOREIGN KEY(conversation_id) REFERENCES conversations(conversation_id) ON DELETE CASCADE
);

CREATE INDEX idx_messages_conversation_sequence
    ON messages(conversation_id, sequence_no);

CREATE TABLE tool_executions (
    execution_id TEXT PRIMARY KEY,
    task_id TEXT,
    conversation_id TEXT,
    tool_name TEXT NOT NULL,
    status TEXT NOT NULL,
    approval_id TEXT,
    logical_call_id TEXT,
    idempotency_key TEXT,
    backend_type TEXT NOT NULL,
    backend_execution_id TEXT,
    backend_labels_json TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(conversation_id) REFERENCES conversations(conversation_id) ON DELETE SET NULL
);

CREATE INDEX idx_tool_executions_status
    ON tool_executions(status);

CREATE TABLE approval_requests (
    approval_id TEXT PRIMARY KEY,
    execution_id TEXT NOT NULL UNIQUE,
    approval_fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,
    approved_by TEXT,
    approved_at TEXT,
    expires_at TEXT,
    consumed_at TEXT,
    FOREIGN KEY(execution_id) REFERENCES tool_executions(execution_id) ON DELETE CASCADE
);

CREATE TABLE audit_logs (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    execution_id TEXT,
    tool_name TEXT NOT NULL,
    decision TEXT,
    reason TEXT,
    resource_paths_json TEXT NOT NULL DEFAULT '[]',
    status TEXT,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX idx_audit_logs_execution
    ON audit_logs(execution_id);

CREATE TABLE skill_invocations (
    invocation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id TEXT NOT NULL,
    skill_version TEXT,
    manifest_hash TEXT,
    call_mode TEXT,
    task_id TEXT,
    execution_id TEXT,
    created_at TEXT NOT NULL
);
