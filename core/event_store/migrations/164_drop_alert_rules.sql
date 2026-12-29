-- Migration 164: drop alert_rules, the table nothing reads or writes.
--
-- Its only reader and writer was projections/core/alerts/rule_manager.py (RuleManager), deleted in
-- PR #1073 with the rest of the dead projections/ modules. No code, Rust crate, skill or hook names
-- the table; the one live-database finding is two rows, both 'Test Alert Rule', left by the deleted
-- RuleManager test fixture writing into a real home.
--
-- DROP-SAFETY: alert_rules has no reader or writer left in the repository and holds only two
-- fixture rows ('Test Alert Rule', skill.success_rate < 0.8) from the deleted RuleManager tests, so
-- the drop loses no data that anything consumes; the paired rollback recreates the empty table.

DROP INDEX IF EXISTS idx_alert_rules_enabled;
DROP TABLE IF EXISTS alert_rules;
