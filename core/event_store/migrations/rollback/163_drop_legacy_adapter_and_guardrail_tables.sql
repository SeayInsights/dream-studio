-- Rollback for migration 163: recreate dropped adapter authority/accounting and guardrail tables.

CREATE TABLE IF NOT EXISTS adapter_authority_profiles (
    adapter_id TEXT PRIMARY KEY,
    adapter_type TEXT NOT NULL,
    adapter_name TEXT NOT NULL,
    authority_role TEXT NOT NULL DEFAULT 'projection',
    owns_source_of_truth INTEGER NOT NULL DEFAULT 0,
    config_projection_path TEXT,
    supported_context_packets_json TEXT NOT NULL DEFAULT '[]',
    supported_result_types_json TEXT NOT NULL DEFAULT '[]',
    stale_detection_policy_json TEXT NOT NULL DEFAULT '{}',
    source_refs_json TEXT NOT NULL DEFAULT '[]',
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (adapter_type IN ('claude', 'codex', 'cursor', 'copilot', 'chatgpt', 'mcp', 'local_model', 'shell', 'other')),
    CHECK (authority_role IN ('projection', 'executor', 'reviewer', 'observer')),
    CHECK (owns_source_of_truth = 0)
);

CREATE TABLE IF NOT EXISTS ai_adapter_accounting_profiles (
    profile_id TEXT PRIMARY KEY,
    adapter_id TEXT NOT NULL,
    provider TEXT,
    model_id TEXT,
    configuration_label TEXT NOT NULL,
    billing_mode TEXT NOT NULL,
    token_visibility TEXT NOT NULL,
    cost_visibility TEXT NOT NULL,
    usage_source TEXT NOT NULL,
    cost_source TEXT NOT NULL DEFAULT 'unavailable',
    confidence TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    notes TEXT,
    source_refs_json TEXT NOT NULL DEFAULT '[]',
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (billing_mode IN (
        'subscription_plan', 'plan_allowance', 'token_metered', 'api_metered',
        'credit_metered', 'enterprise_contract', 'unknown', 'unavailable'
    )),
    CHECK (token_visibility IN ('exact', 'partial', 'estimated', 'unavailable')),
    CHECK (cost_visibility IN (
        'exact', 'provider_reported', 'estimated', 'allocated_subscription_cost',
        'unavailable', 'unknown'
    )),
    CHECK (usage_source IN (
        'provider_metadata', 'provider_usage_export', 'local_telemetry',
        'plan_usage_panel', 'manual_config', 'unavailable'
    )),
    CHECK (cost_source IN (
        'provider_metadata', 'provider_usage_export', 'billing_api',
        'plan_allocation_config', 'local_estimate', 'unavailable', 'unknown'
    )),
    CHECK (confidence IN ('high', 'medium', 'low', 'unknown')),
    CHECK (active IN (0, 1)),
    FOREIGN KEY (adapter_id) REFERENCES adapter_authority_profiles(adapter_id)
);

CREATE TABLE IF NOT EXISTS ai_usage_operational_records (
    usage_record_id TEXT PRIMARY KEY,
    project_id TEXT,
    milestone_id TEXT,
    task_id TEXT,
    work_order_id TEXT,
    process_run_id TEXT,
    adapter_id TEXT NOT NULL,
    provider TEXT,
    model_id TEXT,
    accounting_profile_id TEXT,
    token_usage_id TEXT,
    billing_mode TEXT NOT NULL DEFAULT 'unknown',
    token_visibility TEXT NOT NULL DEFAULT 'unavailable',
    cost_visibility TEXT NOT NULL DEFAULT 'unknown',
    usage_source TEXT NOT NULL DEFAULT 'local_telemetry',
    cost_source TEXT NOT NULL DEFAULT 'unknown',
    confidence TEXT NOT NULL DEFAULT 'unknown',
    input_tokens INTEGER,
    output_tokens INTEGER,
    cached_tokens INTEGER,
    total_tokens INTEGER,
    cost_amount NUMERIC(20, 8),
    cost_currency TEXT,
    run_count INTEGER NOT NULL DEFAULT 1,
    files_touched_json TEXT NOT NULL DEFAULT '[]',
    commands_run_json TEXT NOT NULL DEFAULT '[]',
    validation_result TEXT,
    pr_result_outcome TEXT,
    success INTEGER,
    failure_reason TEXT,
    rework_needed INTEGER,
    security_findings_json TEXT NOT NULL DEFAULT '[]',
    readiness_findings_json TEXT NOT NULL DEFAULT '[]',
    duration_ms INTEGER,
    source_refs_json TEXT NOT NULL DEFAULT '[]',
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (billing_mode IN (
        'subscription_plan', 'plan_allowance', 'token_metered', 'api_metered',
        'credit_metered', 'enterprise_contract', 'unknown', 'unavailable'
    )),
    CHECK (token_visibility IN ('exact', 'partial', 'estimated', 'unavailable')),
    CHECK (cost_visibility IN (
        'exact', 'provider_reported', 'estimated', 'allocated_subscription_cost',
        'unavailable', 'unknown'
    )),
    CHECK (usage_source IN (
        'provider_metadata', 'provider_usage_export', 'local_telemetry',
        'plan_usage_panel', 'manual_config', 'unavailable'
    )),
    CHECK (cost_source IN (
        'provider_metadata', 'provider_usage_export', 'billing_api',
        'plan_allocation_config', 'local_estimate', 'unavailable', 'unknown'
    )),
    CHECK (confidence IN ('high', 'medium', 'low', 'unknown')),
    CHECK (success IN (0, 1) OR success IS NULL),
    CHECK (rework_needed IN (0, 1) OR rework_needed IS NULL),
    FOREIGN KEY (adapter_id) REFERENCES adapter_authority_profiles(adapter_id),
    FOREIGN KEY (accounting_profile_id) REFERENCES ai_adapter_accounting_profiles(profile_id)
);

CREATE TABLE IF NOT EXISTS guardrail_decisions (
    decision_id TEXT PRIMARY KEY,
    rule_id TEXT NOT NULL,
    event_id TEXT,
    action TEXT NOT NULL CHECK (action IN ('allow', 'block', 'require_approval', 'advisory')),
    message TEXT NOT NULL,
    evaluated_at TEXT NOT NULL,
    metadata TEXT
);
CREATE INDEX IF NOT EXISTS idx_guardrail_decisions_rule_id ON guardrail_decisions(rule_id);
CREATE INDEX IF NOT EXISTS idx_guardrail_decisions_evaluated_at ON guardrail_decisions(evaluated_at);
CREATE INDEX IF NOT EXISTS idx_guardrail_decisions_action ON guardrail_decisions(action);
CREATE VIEW IF NOT EXISTS vw_guardrail_decisions AS
SELECT
    decision_id,
    rule_id,
    action AS decision,
    event_id,
    evaluated_at AS event_timestamp,
    message AS reason
FROM guardrail_decisions
ORDER BY evaluated_at DESC;

-- Indexes the dropped tables carried at version 162 (the originals plus the foreign-key
-- indexes migration 160 added). Dropping a table dropped them, and recreating only the
-- tables left a database at 162 without them: found by comparing the schema after a rollback
-- with a fresh database migrated to 162 (rust/ds-store/tests/rollback.rs).
CREATE INDEX IF NOT EXISTS idx_ai_accounting_profiles_adapter
ON ai_adapter_accounting_profiles(adapter_id, provider, model_id, active);
CREATE INDEX IF NOT EXISTS idx_ai_usage_operational_process
ON ai_usage_operational_records(process_run_id, adapter_id, model_id);
CREATE INDEX IF NOT EXISTS idx_ai_usage_operational_scope
ON ai_usage_operational_records(project_id, milestone_id, task_id, work_order_id, adapter_id);
CREATE INDEX IF NOT EXISTS idx_ai_usage_operational_records_accounting_profile_id ON ai_usage_operational_records(accounting_profile_id) WHERE accounting_profile_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_ai_usage_operational_records_adapter_id ON ai_usage_operational_records(adapter_id);
CREATE INDEX IF NOT EXISTS idx_ai_usage_operational_records_milestone_id ON ai_usage_operational_records(milestone_id) WHERE milestone_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_ai_usage_operational_records_task_id ON ai_usage_operational_records(task_id) WHERE task_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_ai_usage_operational_records_work_order_id ON ai_usage_operational_records(work_order_id) WHERE work_order_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_guardrail_decisions_event_id ON guardrail_decisions(event_id) WHERE event_id IS NOT NULL;
