-- Migration 163: drop legacy adapter authority/accounting and guardrail tables.
--
-- Removes:
--   - vw_guardrail_decisions + guardrail_decisions (guardrails/ subsystem retired in PR #1000)
--   - ai_usage_operational_records + ai_adapter_accounting_profiles + adapter_authority_profiles
--     (legacy adapter authority/accounting tables; dropped in child-first order)

DROP VIEW IF EXISTS vw_guardrail_decisions;
DROP INDEX IF EXISTS idx_guardrail_decisions_rule_id;
DROP INDEX IF EXISTS idx_guardrail_decisions_evaluated_at;
DROP INDEX IF EXISTS idx_guardrail_decisions_action;
DROP TABLE IF EXISTS guardrail_decisions;

DROP TABLE IF EXISTS ai_usage_operational_records;
DROP TABLE IF EXISTS ai_adapter_accounting_profiles;
DROP TABLE IF EXISTS adapter_authority_profiles;
