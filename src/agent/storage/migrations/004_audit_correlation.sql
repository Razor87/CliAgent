ALTER TABLE audit_logs ADD COLUMN policy_version TEXT;

ALTER TABLE audit_logs ADD COLUMN trace_id TEXT;

ALTER TABLE audit_logs ADD COLUMN span_id TEXT;

CREATE INDEX idx_audit_logs_trace
    ON audit_logs(trace_id);

CREATE INDEX idx_audit_logs_execution_span
    ON audit_logs(execution_id, span_id);
