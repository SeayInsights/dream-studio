//! Parity between `core.analytics.aggregate_metrics.run_aggregation` and
//! `ds_analytics::run_aggregation`.
//!
//! Each scenario is a list of steps (SQL against the source, an aggregation at a pinned clock,
//! removing the source). Python's aggregation ran it once, in a process of its own with
//! `DREAM_STUDIO_HOME` pointing at the scenario, and the summary document and every rollup table
//! after each aggregation were recorded as text in `tests/golden/aggregate_*.json` (see
//! `ds-golden`; `rust/tools/regen-golden.sh` re-records them). The port runs the same steps on
//! its own database and compares each one. No Python runs in a normal `cargo test`.
//!
//! Normalised before comparing: the `source_db` row of `_aggregate_meta`, which is the path of
//! the scenario's `studio.db` (a temp directory, and a platform's separators): it is checked to be
//! exactly that path on each side and replaced by `<state-dir>/studio.db`; and the double quotes in
//! the summary's text (`unquoted`): DuckDB's wording of one constraint message depends on its version
//! (`finding_rollups.day` in 1.5, `finding_rollups."day"` in newer releases), so the recording holds the
//! unquoted text, whichever DuckDB made it, and CI's `DS_GOLDEN=check` compares unquoted text on both
//! sides. Only quotes are hidden: which rollup failed, the error class and the rest of the sentence
//! are compared (`unquoting_hides_only_quotes`). The summary has
//! no clock, path or platform text of its own: the clock is the `now` the step pins, and the one
//! error document (`Could not connect to studio.db: ...`) carries SQLite's message, not a path.

use std::path::{Path, PathBuf};

use ds_golden::{assert_same, golden, rust_bootstrap};
use serde_json::{json, Value};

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
from core.analytics import aggregate_metrics as m
from core.analytics.duckdb_store import analytics_db_path, connect_analytics

fixed = dt.datetime.fromisoformat(sys.argv[1])
class Clock:
    @staticmethod
    def now(tz=None):
        return fixed
m.datetime = Clock
result = m.run_aggregation()
conn = connect_analytics(analytics_db_path())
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

/// The `source_db` meta row is the scenario's own `studio.db` path: check it, then replace it.
fn normalise_meta(dump: &mut Value, studio: &Path) {
    let mut seen = false;
    for row in dump["_aggregate_meta"].as_array_mut().unwrap() {
        if row[0] == "source_db" {
            assert_eq!(row[1], json!(studio.to_string_lossy()), "source_db label");
            row[1] = json!("<state-dir>/studio.db");
            seen = true;
        }
    }
    assert!(seen, "no source_db row in _aggregate_meta");
}

/// One step of a scenario.
#[derive(Clone, Copy)]
enum Step {
    /// SQL run against the source database, foreign keys off.
    Sql(&'static str),
    /// Aggregate at this clock.
    Run(&'static str),
    RemoveSource,
}

fn describe(steps: &[Step]) -> Value {
    json!(steps
        .iter()
        .map(|s| match s {
            Step::Sql(sql) => json!({"sql": sql}),
            Step::Run(now) => json!({"run": now}),
            Step::RemoveSource => json!("remove_source"),
        })
        .collect::<Vec<_>>())
}

struct Scenario {
    dir: tempfile::TempDir,
}

impl Scenario {
    fn state(&self, side: &str) -> PathBuf {
        self.dir.path().join(side).join("state")
    }

    fn studio(&self, side: &str) -> PathBuf {
        self.state(side).join("studio.db")
    }

    /// A scenario directory with a migrated `studio.db` for `side` (`rs`, or `py` when recording).
    fn new(side: &str, bootstrap: impl FnOnce(&Path)) -> Self {
        let s = Scenario {
            dir: tempfile::tempdir().unwrap(),
        };
        std::fs::create_dir_all(s.state(side)).unwrap();
        bootstrap(&s.studio(side));
        s
    }

    /// Run `sql` against the source of `side`.
    fn apply(&self, side: &str, sql: &str) {
        let conn = rusqlite::Connection::open(self.studio(side)).unwrap();
        conn.execute_batch(&format!("PRAGMA foreign_keys = OFF; {sql}"))
            .unwrap();
    }

    fn remove_source(&self, side: &str) {
        std::fs::remove_file(self.studio(side)).unwrap();
    }

    fn rows(&self, side_table: &str) -> usize {
        let conn = duckdb::Connection::open(self.state("rs").join("aggregate_metrics.db")).unwrap();
        conn.query_row(&format!("SELECT COUNT(*) FROM {side_table}"), [], |r| {
            r.get::<_, i64>(0)
        })
        .unwrap() as usize
    }
}

/// What Python's aggregation left after each `Run` step: its summary and every rollup table.
fn record(py: &ds_golden::Python, steps: &[Step]) -> Value {
    let s = Scenario::new("py", |db| py.bootstrap(db));
    let dumps = serde_json::to_string(DUMPS).unwrap();
    let home = s.dir.path().join("py");
    let mut out = Vec::new();
    for step in steps {
        match step {
            Step::Sql(sql) => s.apply("py", sql),
            Step::RemoveSource => s.remove_source("py"),
            Step::Run(now) => {
                let mut run: Value = serde_json::from_str(&py.run_env(
                    PY_RUN,
                    &[now, &dumps],
                    &[("DREAM_STUDIO_HOME", home.to_str().unwrap())],
                ))
                .unwrap();
                // The recording must not depend on the DuckDB that made it: see `unquoted`.
                run["result"] = unquoted(&run["result"]);
                // An unreadable source returns before the meta table is written to.
                if run["result"].get("error").is_none() {
                    normalise_meta(&mut run["dump"], &s.studio("py"));
                }
                out.push(run);
            }
        }
    }
    json!(out)
}

/// Run `steps` through the port, comparing each aggregation with the recorded one. `after` sees
/// the summary and the scenario after every aggregation.
fn play(name: &str, steps: &[Step], mut after: impl FnMut(usize, &Value, &Scenario)) -> Vec<Value> {
    let want = golden(
        env!("CARGO_MANIFEST_DIR"),
        name,
        &json!({"steps": describe(steps), "dumps": DUMPS}),
        |py| record(py, steps),
    );
    let want = want.as_array().unwrap();
    let s = Scenario::new("rs", rust_bootstrap);
    let mut run = 0;
    let mut summaries = Vec::new();
    for step in steps {
        match step {
            Step::Sql(sql) => s.apply("rs", sql),
            Step::RemoveSource => s.remove_source("rs"),
            Step::Run(now) => {
                let analytics = s.state("rs").join("aggregate_metrics.db");
                let got =
                    ds_analytics::run_aggregation(&analytics, &s.studio("rs"), &s.state("rs"), now)
                        .unwrap();
                assert_same(
                    &unquoted(&got),
                    &unquoted(&want[run]["result"]),
                    &format!("run {run}: summary"),
                );
                let conn = duckdb::Connection::open(&analytics).unwrap();
                let mut dump = serde_json::Map::new();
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
                    dump.insert((*table).to_string(), json!(rows));
                }
                let mut dump = Value::Object(dump);
                if got.get("error").is_none() {
                    normalise_meta(&mut dump, &s.studio("rs"));
                }
                for (table, _) in DUMPS {
                    assert_same(
                        &dump[*table],
                        &want[run]["dump"][*table],
                        &format!("run {run}: {table}"),
                    );
                }
                drop(conn);
                after(run, &got, &s);
                summaries.push(got);
                run += 1;
            }
        }
    }
    assert_eq!(
        run,
        want.len(),
        "the recording has a different number of runs"
    );
    summaries
}

/// A column named `day` is quoted in a DuckDB constraint message by some versions and not by others;
/// the text is otherwise the same. Applied to the summary (never to a table dump) on the recording
/// and on the port's side, so the fixture is the same whichever DuckDB recorded or checks it.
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
const T3: &str = "2026-03-06T08:09:10.500000+00:00";

fn summary<'a>(v: &'a Value, table: &str) -> &'a Value {
    &v["tables_written"][table]
}

#[test]
fn rollups_match_python_and_a_second_run_replaces_rows() {
    let steps = [
        Step::Sql(FINDINGS),
        Step::Sql(SCANS),
        Step::Run(T1),
        // Running again changes nothing but the clock.
        Step::Run(T2),
        Step::Sql(CHANGES),
        Step::Run(T3),
    ];
    play("aggregate_rollups", &steps, |run, got, s| match run {
        0 => {
            // The scenario has to reach what it exists to cover.
            assert_eq!(got["status"], "ok");
            assert_eq!(summary(got, "finding_rollups"), &json!(3));
            assert_eq!(summary(got, "rule_fire_rates"), &json!(3));
            assert_eq!(summary(got, "baseline_trends"), &json!(5));
            assert_eq!(summary(got, "pattern_catalog"), &json!(4));
            assert_eq!(
                (s.rows("finding_rollups"), s.rows("pattern_catalog")),
                (3, 4)
            );
        }
        2 => {
            assert_eq!(summary(got, "baseline_trends"), &json!(4));
            assert_eq!(summary(got, "finding_rollups"), &json!(4));
            // p2's rows survive their sources: INSERT OR REPLACE never deletes.
            assert_eq!(
                (s.rows("baseline_trends"), s.rows("finding_rollups")),
                (5, 4)
            );
        }
        _ => {}
    });
}

#[test]
fn an_empty_source_writes_no_rows_but_the_meta() {
    let r = play("aggregate_empty", &[Step::Run(T1)], |_, got, s| {
        assert_eq!(summary(got, "finding_rollups"), &json!(0));
        assert_eq!(s.rows("_aggregate_meta"), 2);
    });
    assert_eq!(r.len(), 1);
}

#[test]
fn a_missing_source_table_is_reported_per_rollup() {
    let r = play(
        "aggregate_missing_scan_runs",
        &[
            Step::Sql(FINDINGS),
            Step::Sql(SCANS),
            Step::Sql("DROP TABLE scan_runs"),
            Step::Run(T1),
        ],
        |_, _, _| {},
    );
    assert!(summary(&r[0], "baseline_trends")
        .as_str()
        .unwrap()
        .starts_with("error: no such table"));
    assert_eq!(summary(&r[0], "finding_rollups"), &json!(3));

    let r = play(
        "aggregate_missing_security_events",
        &[
            Step::Sql(FINDINGS),
            Step::Sql(SCANS),
            Step::Sql("DROP TABLE security_events"),
            Step::Run(T1),
        ],
        |_, _, _| {},
    );
    assert!(summary(&r[0], "finding_rollups")
        .as_str()
        .unwrap()
        .starts_with("error: "));
    assert!(summary(&r[0], "rule_fire_rates")
        .as_str()
        .unwrap()
        .starts_with("error: "));
    assert_eq!(summary(&r[0], "pattern_catalog"), &json!(4));
}

#[test]
fn a_constraint_violation_fails_one_rollup_and_leaves_the_rest() {
    let r = play(
        "aggregate_constraint_violation",
        &[
            Step::Sql(FINDINGS),
            Step::Sql(SCANS),
            // `date('garbage')` is NULL and the rollup's `day` is NOT NULL.
            Step::Sql(
                "INSERT INTO security_events (event_id, event_kind, project_id, severity, created_at)
                 VALUES ('bad', 'finding.recorded', 'p1', 'high', 'garbage')",
            ),
            Step::Run(T1),
        ],
        |_, _, s| assert_eq!(s.rows("finding_rollups"), 0),
    );
    let e = summary(&r[0], "finding_rollups").as_str().unwrap();
    assert!(e.starts_with("error: ") && e.contains("NOT NULL"), "{e}");
    assert_eq!(summary(&r[0], "baseline_trends"), &json!(5));
}

#[test]
fn an_unreadable_source_returns_the_error_document() {
    let r = play(
        "aggregate_unreadable_source",
        &[Step::RemoveSource, Step::Run(T1)],
        // The store was created and its schema ensured before the source was opened.
        |_, _, s| assert_eq!(s.rows("finding_rollups"), 0),
    );
    assert!(r[0]["error"]
        .as_str()
        .unwrap()
        .starts_with("Could not connect to studio.db: "));
    assert_eq!(r[0]["tables_written"], json!({}));
}

#[test]
fn unquoting_hides_only_quotes() {
    let old = json!({"finding_rollups": "error: Constraint Error: NOT NULL constraint failed: finding_rollups.day"});
    let new = json!({"finding_rollups": "error: Constraint Error: NOT NULL constraint failed: finding_rollups.\"day\""});
    assert_eq!(unquoted(&old), unquoted(&new));
    // A different column, rollup, error class or count is still a difference.
    for different in [
        "error: Constraint Error: NOT NULL constraint failed: finding_rollups.month",
        "error: Constraint Error: NOT NULL constraint failed: rule_fire_rates.day",
        "error: Binder Error: NOT NULL constraint failed: finding_rollups.day",
    ] {
        assert_ne!(
            unquoted(&old),
            unquoted(&json!({"finding_rollups": different}))
        );
    }
    assert_ne!(unquoted(&old), unquoted(&json!({"finding_rollups": 3})));
}
