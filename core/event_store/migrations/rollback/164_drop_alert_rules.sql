-- Rollback for migration 164: recreate alert_rules and its index (empty; the two fixture rows the
-- drop discarded are not recoverable from the migration alone).

CREATE TABLE IF NOT EXISTS alert_rules (
    rule_id TEXT PRIMARY KEY,
    rule_name TEXT NOT NULL,
    metric_path TEXT NOT NULL,      -- Path to metric being monitored (e.g., 'skill.success_rate', 'api.latency_p95')
    condition TEXT NOT NULL,         -- Comparison operator: 'gt', 'lt', 'eq', 'gte', 'lte'
    threshold REAL,                  -- Threshold value to trigger alert
    severity TEXT,                   -- Alert severity: 'info', 'warning', 'critical'
    enabled BOOLEAN DEFAULT 1        -- Whether rule is active
);

CREATE INDEX IF NOT EXISTS idx_alert_rules_enabled ON alert_rules(enabled, severity);
