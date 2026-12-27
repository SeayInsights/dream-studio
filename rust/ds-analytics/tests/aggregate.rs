//! Parity between `core.analytics.aggregate_metrics.run_aggregation` and
//! `ds_analytics::run_aggregation`.
//!
//! Each scenario builds one migrated `studio.db`, copies it, and runs the Python aggregation (in a
//! process of its own, with `DREAM_STUDIO_HOME` pointing at the scenario) and the port over the
//! two copies with the same clock. The summary document and every rollup table are compared as
//! text. Skipped, with a message, when no Python 3.11+ with `duckdb` that can import `core` is
//! found (set `DS_PYTHON`).

use std::path::PathBuf;

use serde_json::{json, Value};

mod common;
use common::{py, py_with, usable_python, BOOTSTRAP};

const DUMPS: &[(&str, &str)] = &[
    ("finding_rollups", "project_id, skill_id, severity, day"),
    ("rule_fire_rates", "rule_id, skill_id"),
    ("baseline_trends", "project_id, skill_id"),
    ("guard_calibration", "rule_id"),
    ("pattern_catalog", "pattern_id"),
    (
        "recommendation_outcomes",
        "rule_id, project_id, recommendation_type",
    ),
    ("_aggregate_meta", "key"),
];

const PY_RUN: &str = r#"
import datetime as dt, json, sys
import duckdb
from core.analytics import aggregate_metrics as m
from core.analytics.duckdb_store import analytics_db_path

fixed = dt.datetime.fromisoformat(sys.argv[1])
class Clock:
    @staticmethod
    def now(tz=None):
        return fixed
m.datetime = Clock
result = m.run_aggregation()
conn = duckdb.connect(str(analytics_db_path()))
dump = {}
for table, order in json.loads(sys.argv[2]):
    rows = conn.execute(f"SELECT COLUMNS(*)::VARCHAR FROM {table} ORDER BY {order}").fetchall()
    dump[table] = [list(r) for r in rows]
print(json.dumps({"result": result, "dump": dump}))
"#;

const FINDINGS: &str = "
INSERT INTO security_events (event_id, parent_event_id, event_kind, project_id, vuln_class, severity, body, created_at) VALUES
 ('f1', NULL, 'finding.recorded', 'p1', 'injection', 'high', NULL, '2026-01-01 10:00:00'),
 ('f2', NULL, 'finding.recorded', 'p1', 'injection', 'high', NULL, '2026-01-01 11:00:00'),
 ('f3', NULL, 'finding.recorded', 'p1', 'auth', 'low', NULL, '2026-01-02 09:00:00'),
 ('f4', NULL, 'finding.recorded', 'p2', NULL, NULL, NULL, '2026-01-03 09:00:00'),
 ('f5', NULL, 'finding.recorded', NULL, 'xss', 'high', NULL, '2026-01-03 10:00:00'),
 ('f6', NULL, 'finding.recorded', 'p1', 'injection', 'high', NULL, '2026-01-01 12:00:00'),
 ('k1', NULL, 'scan_run.started', 'p1', 'injection', 'high', NULL, '2026-01-01 13:00:00'),
 ('s1', 'f1', 'finding.resolved', 'p1', NULL, NULL, 'resolved: shipped', '2026-01-05 00:00:00'),
 ('s2', 'f2', 'finding.status_changed', 'p1', NULL, NULL, 'fixed', '2026-01-05 01:00:00'),
 ('s3', 'f3', 'finding.status_changed', 'p1', NULL, NULL, 'wontfix: not applicable', '2026-01-06 00:00:00'),
 ('s4', 'f3', 'finding.status_changed', 'p1', NULL, NULL, 'open : reopened', '2026-01-07 00:00:00'),
 ('s5', 'f4', 'finding.status_changed', 'p2', NULL, NULL, 'fixed', '2026-01-08 00:00:00'),
 ('s6', 'f4', 'finding.status_changed', 'p2', NULL, NULL, 'open', '2026-01-08 00:00:00');
";

const SCANS: &str = "
INSERT INTO scan_runs (scan_id, project_id, is_baseline, findings_count, status, started_at, skill_id) VALUES
 ('r1', 'p1', 1, 10, 'completed', '2026-02-01T00:00:00Z', 'security'),
 ('r2', 'p1', 0, 4, 'completed', '2026-02-02T00:00:00Z', 'security'),
 ('r3', 'p1', 0, 5, 'completed', '2026-02-03T00:00:00Z', 'security'),
 ('r4', 'p1', 0, 99, 'running', '2026-02-04T00:00:00Z', 'security'),
 ('r5', 'p1', 0, 3, 'completed', '2026-02-05T00:00:00Z', 'sast'),
 ('r6', 'p2', 1, 2, 'completed', '2026-02-06T00:00:00Z', 'security'),
 ('r7', 'p2', 0, 5, 'completed', '2026-02-07T00:00:00Z', 'security'),
 ('r8', 'p3', 1, 3, 'completed', '2026-02-08T00:00:00Z', 'sécurité'),
 ('r9', 'p3', 0, 3, 'completed', '2026-02-09T00:00:00Z', 'sécurité'),
 ('r10', 'p4', 0, 0, 'completed', '2026-02-10T00:00:00Z', 'security'),
 ('r11', 'p4', 0, 0, 'completed', '2026-02-11T00:00:00Z', 'security');
";

/// Between the two runs of the first scenario: a row changes, one goes, one arrives, and a whole
/// project's scans disappear (its old rollup rows stay, as `INSERT OR REPLACE` never deletes).
const CHANGES: &str = "
UPDATE scan_runs SET findings_count = 20 WHERE scan_id = 'r3';
DELETE FROM security_events WHERE event_id = 'f6';
INSERT INTO security_events (event_id, event_kind, project_id, vuln_class, severity, created_at)
 VALUES ('f7', 'finding.recorded', 'p9', 'crypto', 'high', '2026-01-09 09:00:00');
DELETE FROM scan_runs WHERE project_id = 'p2';
";

struct Scenario {
    exe: String,
    dir: tempfile::TempDir,
}

impl Scenario {
    fn new(exe: &str) -> Self {
        let s = Scenario {
            exe: exe.to_string(),
            dir: tempfile::tempdir().unwrap(),
        };
        for side in ["py", "rs"] {
            std::fs::create_dir_all(s.state(side)).unwrap();
        }
        py(exe, BOOTSTRAP, &[s.studio("py").to_str().unwrap()]).unwrap();
        std::fs::copy(s.studio("py"), s.studio("rs")).unwrap();
        s
    }

    fn state(&self, side: &str) -> PathBuf {
        self.dir.path().join(side).join("state")
    }

    fn studio(&self, side: &str) -> PathBuf {
        self.state(side).join("studio.db")
    }

    /// Run `sql` against both copies of the source.
    fn apply(&self, sql: &str) {
        for side in ["py", "rs"] {
            let conn = rusqlite::Connection::open(self.studio(side)).unwrap();
            conn.execute_batch(&format!("PRAGMA foreign_keys = OFF; {sql}"))
                .unwrap();
        }
    }

    fn remove_source(&self) {
        for side in ["py", "rs"] {
            std::fs::remove_file(self.studio(side)).unwrap();
        }
    }

    /// Aggregate with both implementations at `now`; return the summary (checked equal) after
    /// checking every rollup table is equal too.
    fn run(&self, now: &str) -> Value {
        let dumps = serde_json::to_string(DUMPS).unwrap();
        let home = self.dir.path().join("py");
        let want: Value = serde_json::from_str(
            &py_with(
                &self.exe,
                PY_RUN,
                &[now, &dumps],
                &[("DREAM_STUDIO_HOME", home.to_str().unwrap())],
            )
            .unwrap(),
        )
        .unwrap();

        let analytics = self.state("rs").join("aggregate_metrics.db");
        let got =
            ds_analytics::run_aggregation(&analytics, &self.studio("rs"), &self.state("py"), now)
                .unwrap();
        assert_eq!(unquoted(&got), unquoted(&want["result"]), "summary differs");
        let conn = duckdb::Connection::open(&analytics).unwrap();
        for (table, order) in DUMPS {
            let mut stmt = conn
                .prepare(&format!(
                    "SELECT COLUMNS(*)::VARCHAR FROM {table} ORDER BY {order}"
                ))
                .unwrap();
            let n = stmt.column_count();
            let rows: Vec<Value> = stmt
                .query_map([], |r| {
                    (0..n)
                        .map(|i| r.get::<_, Option<String>>(i))
                        .collect::<Result<Vec<_>, _>>()
                        .map(|v| json!(v))
                })
                .unwrap()
                .map(Result::unwrap)
                .collect();
            assert_eq!(json!(rows), want["dump"][table], "{table} differs");
        }
        got
    }

    fn rows(&self, side_table: &str) -> usize {
        let conn = duckdb::Connection::open(self.state("rs").join("aggregate_metrics.db")).unwrap();
        conn.query_row(&format!("SELECT COUNT(*) FROM {side_table}"), [], |r| {
            r.get::<_, i64>(0)
        })
        .unwrap() as usize
    }
}

/// DuckDB 2.0 quotes a column named `day` in a constraint message, 1.5 does not; the text is
/// otherwise the same.
fn unquoted(v: &Value) -> Value {
    match v {
        Value::String(s) => Value::String(s.replace('"', "")),
        Value::Array(a) => Value::Array(a.iter().map(unquoted).collect()),
        Value::Object(o) => {
            Value::Object(o.iter().map(|(k, v)| (k.clone(), unquoted(v))).collect())
        }
        other => other.clone(),
    }
}

const T1: &str = "2026-03-04T05:06:07.123456+00:00";
const T2: &str = "2026-03-05T00:00:00+00:00";

fn summary<'a>(v: &'a Value, table: &str) -> &'a Value {
    &v["tables_written"][table]
}

#[test]
fn rollups_match_python_and_a_second_run_replaces_rows() {
    let Some(exe) = usable_python() else { return };
    let s = Scenario::new(&exe);
    s.apply(FINDINGS);
    s.apply(SCANS);
    let first = s.run(T1);
    // The scenario has to reach what it exists to cover.
    assert_eq!(first["status"], "ok");
    assert_eq!(summary(&first, "finding_rollups"), &json!(3));
    assert_eq!(summary(&first, "rule_fire_rates"), &json!(3));
    assert_eq!(summary(&first, "baseline_trends"), &json!(5));
    assert_eq!(summary(&first, "pattern_catalog"), &json!(4));
    assert_eq!(
        (s.rows("finding_rollups"), s.rows("pattern_catalog")),
        (3, 4)
    );

    // Running again changes nothing but the clock.
    s.run(T2);
    s.apply(CHANGES);
    let third = s.run("2026-03-06T08:09:10.500000+00:00");
    assert_eq!(summary(&third, "baseline_trends"), &json!(4));
    assert_eq!(summary(&third, "finding_rollups"), &json!(4));
    // p2's rows survive their sources: INSERT OR REPLACE never deletes.
    assert_eq!(
        (s.rows("baseline_trends"), s.rows("finding_rollups")),
        (5, 4)
    );
}

#[test]
fn an_empty_source_writes_no_rows_but_the_meta() {
    let Some(exe) = usable_python() else { return };
    let s = Scenario::new(&exe);
    let r = s.run(T1);
    assert_eq!(summary(&r, "finding_rollups"), &json!(0));
    assert_eq!(s.rows("_aggregate_meta"), 2);
}

#[test]
fn a_missing_source_table_is_reported_per_rollup() {
    let Some(exe) = usable_python() else { return };
    let s = Scenario::new(&exe);
    s.apply(FINDINGS);
    s.apply(SCANS);
    s.apply("DROP TABLE scan_runs");
    let r = s.run(T1);
    assert!(summary(&r, "baseline_trends")
        .as_str()
        .unwrap()
        .starts_with("error: no such table"));
    assert_eq!(summary(&r, "finding_rollups"), &json!(3));

    let s = Scenario::new(&exe);
    s.apply(FINDINGS);
    s.apply(SCANS);
    s.apply("DROP TABLE security_events");
    let r = s.run(T1);
    assert!(summary(&r, "finding_rollups")
        .as_str()
        .unwrap()
        .starts_with("error: "));
    assert!(summary(&r, "rule_fire_rates")
        .as_str()
        .unwrap()
        .starts_with("error: "));
    assert_eq!(summary(&r, "pattern_catalog"), &json!(4));
}

#[test]
fn a_constraint_violation_fails_one_rollup_and_leaves_the_rest() {
    let Some(exe) = usable_python() else { return };
    let s = Scenario::new(&exe);
    s.apply(FINDINGS);
    s.apply(SCANS);
    // `date('garbage')` is NULL and the rollup's `day` is NOT NULL.
    s.apply(
        "INSERT INTO security_events (event_id, event_kind, project_id, severity, created_at)
         VALUES ('bad', 'finding.recorded', 'p1', 'high', 'garbage')",
    );
    let r = s.run(T1);
    let e = summary(&r, "finding_rollups").as_str().unwrap();
    assert!(e.starts_with("error: ") && e.contains("NOT NULL"), "{e}");
    assert_eq!(summary(&r, "baseline_trends"), &json!(5));
    assert_eq!(s.rows("finding_rollups"), 0);
}

#[test]
fn an_unreadable_source_returns_the_error_document() {
    let Some(exe) = usable_python() else { return };
    let s = Scenario::new(&exe);
    s.remove_source();
    let r = s.run(T1);
    assert!(r["error"]
        .as_str()
        .unwrap()
        .starts_with("Could not connect to studio.db: "));
    assert_eq!(r["tables_written"], json!({}));
    // The store was created and its schema ensured before the source was opened.
    assert_eq!(s.rows("finding_rollups"), 0);
}
