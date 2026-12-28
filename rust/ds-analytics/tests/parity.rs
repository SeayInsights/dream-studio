//! Parity between `core.analytics.duckdb_store` and `ds_analytics`.
//!
//! One scripted history of canonical events goes into a SQLite authority; Python's
//! `ensure_analytics_schema` / `derive_events_fact` built a DuckDB store from it, step by step,
//! and every fact row and every read-model view was recorded as text in
//! `tests/golden/events_fact.json` (see `ds-golden`; `rust/tools/regen-golden.sh` re-records it).
//! The port builds a store from the same history and compares. No Python runs in a normal
//! `cargo test`; recording needs a Python with `duckdb` whose `sqlite` extension is installed or
//! can be downloaded (DuckDB fetches it on first use).
//!
//! What is normalised before comparing, because it is not a property of the derivation: the
//! `_aggregate_meta` freshness stamp (a clock reading; its presence is what is compared). The
//! dumps hold no paths and no platform text: every cell is `COLUMNS(*)::VARCHAR` of rows the
//! scenario inserted, and the object list is `information_schema.tables` names.
//!
//! The Rust DuckDB is v2.0.1 and the Python one is whatever `pip` gave; the comparison is of
//! results, so the two engines have to agree on every function the DDL uses.

use ds_golden::{assert_same, golden, rust_bootstrap, when_checking};
use serde_json::{json, Value};

/// What is compared after each derive: a query, and the order that makes it total.
const DUMPS: &[(&str, &str)] = &[
    ("events_fact", "event_id"),
    ("token_usage_records", "token_usage_id"),
    ("hook_executions", "hook_exec_id"),
    ("validation_failures", "failure_id"),
    ("raw_sessions", "session_id"),
    ("token_model_pricing", "model"),
    ("_aggregate_meta", "key"),
];

const PY_RUN: &str = r#"
import json, sqlite3, sys
from pathlib import Path
from core.analytics.duckdb_store import connect_analytics, derive_events_fact, ensure_analytics_schema
plan = json.load(open(sys.argv[1], encoding='utf-8'))
studio = sys.argv[2]
dumps = json.loads(sys.argv[3])
conn = connect_analytics(Path(studio).parent / "aggregate_metrics.db", read_only=False)
ensure_analytics_schema(conn)

def dump():
    out = {}
    for table, order in dumps:
        rows = conn.execute(f"SELECT COLUMNS(*)::VARCHAR FROM {table} ORDER BY {order}").fetchall()
        out[table] = [list(r) for r in rows]
    out["_objects"] = sorted(
        [r[0], r[1]] for r in conn.execute(
            "SELECT table_name, table_type FROM information_schema.tables "
            "WHERE table_schema = 'main'").fetchall())
    return out

results = []
for step in plan:
    if "sql" in step:
        s = sqlite3.connect(studio)
        for sql, params in step["sql"]:
            s.execute(sql, params)
        s.commit(); s.close()
        results.append(None)
    else:
        added = derive_events_fact(conn, studio, full_rebuild=step["derive"]["full"])
        results.append({"added": added, "dump": dump()})
print(json.dumps(results))
"#;

fn pricing_model() -> String {
    let ddl: Value = serde_json::from_str(include_str!("../analytics_ddl.json")).unwrap();
    ddl["pricing"]
        .as_object()
        .unwrap()
        .keys()
        .next()
        .unwrap()
        .clone()
}

fn ins(table: &str, cols: &[&str], values: Vec<Value>) -> Value {
    let marks = vec!["?"; cols.len()].join(", ");
    json!([
        format!("INSERT INTO {table} ({}) VALUES ({marks})", cols.join(", ")),
        values
    ])
}

#[allow(clippy::too_many_arguments)]
fn ai(
    id: &str,
    ty: &str,
    ts: &str,
    trace: &str,
    payload: &str,
    project: Option<&str>,
    session: Option<&str>,
    model: Option<&str>,
) -> Value {
    ins(
        "ai_canonical_events",
        &[
            "event_id",
            "event_type",
            "event_timestamp",
            "trace",
            "payload",
            "project_id",
            "session_id",
            "model_id",
            "severity",
            "correlation_id",
        ],
        vec![
            json!(id),
            json!(ty),
            json!(ts),
            json!(trace),
            json!(payload),
            json!(project),
            json!(session),
            json!(model),
            json!("info"),
            json!(format!("corr-{id}")),
        ],
    )
}

fn biz(id: &str, ty: &str, ts: &str, trace: &str, payload: &str, project: Option<&str>) -> Value {
    ins(
        "business_canonical_events",
        &[
            "event_id",
            "event_type",
            "event_timestamp",
            "trace",
            "payload",
            "project_id",
            "milestone_id",
            "severity",
        ],
        vec![
            json!(id),
            json!(ty),
            json!(ts),
            json!(trace),
            json!(payload),
            json!(project),
            json!("ms-col"),
            json!("high"),
        ],
    )
}

fn plan() -> Vec<Value> {
    let model = pricing_model();
    let first = vec![
        // Tokens as numbers and as text; dimensions only in the trace; a model only in the payload.
        ai(
            "a01",
            "token.consumed",
            "2026-03-01T10:00:01Z",
            r#"{"work_order_id":"w-1","task_id":"t-1","agent_id":"ag-1","skill_id":"sk-t"}"#,
            &format!(
                r#"{{"input_tokens":"1000","output_tokens":200,"model":"{model}","cache_creation_input_tokens":50,"cache_read_input_tokens":25,"provider":"anthropic","cost_status":"estimated"}}"#
            ),
            Some("p-1"),
            Some("s-1"),
            None,
        ),
        // The column wins over the trace; the model comes from the column.
        ai(
            "a02",
            "token.consumed",
            "2026-03-01T10:00:02Z",
            r#"{"project_id":"trace-p","agent_id":"ag-2"}"#,
            r#"{"input_tokens":7,"output_tokens":"x","model":"unpriced-model"}"#,
            Some("col-p"),
            Some("s-1"),
            Some("m-col"),
        ),
        // A trace that is not JSON gives no dimensions and does not stop the derive.
        ai(
            "a03",
            "token.consumed",
            "2026-03-01T10:00:03Z",
            "not json",
            r#"{"input_tokens":"12.7","duration_ms":"15","exit_code":"0","status":"ok","outcome_status":"done"}"#,
            None,
            None,
            None,
        ),
        ai(
            "a04",
            "system.hook.execution.logged",
            "2026-03-01T10:00:04Z",
            "{}",
            r#"{"hook_name":"pre-push","hook_type":"git","trigger_context":"push","started_at":"2026-03-01T10:00:04Z","completed_at":"2026-03-01T10:00:05Z","duration_ms":1000,"exit_code":0,"status":"passed","output":"ok","error_message":null,"cpu_time_ms":"900","memory_mb":"12.5"}"#,
            None,
            None,
            None,
        ),
        ai(
            "a05",
            "event.validation.failed",
            "2026-03-01T10:00:05Z",
            r#"{"project_id":"p-1"}"#,
            r#"{"invalid_event_type":"nope","errors":["bad type","bad id"]}"#,
            None,
            None,
            None,
        ),
        ai(
            "a06",
            "system.session.recorded",
            "2026-03-01T10:00:06Z",
            "{}",
            r#"{"session_id":"s-9","project_id":"p-1","topic":"t","pipeline_phase":"build","input_tokens":5}"#,
            None,
            None,
            None,
        ),
        ai(
            "a07",
            "system.session.closed",
            "2026-03-01T10:10:06Z",
            "{}",
            r#"{"session_id":"s-9","duration_s":"600.5","tasks_completed":"3","outcome":"success"}"#,
            None,
            None,
            None,
        ),
        // Unicode and an empty payload.
        ai(
            "a08",
            "skill.invoked",
            "2026-03-01T10:00:08Z",
            r#"{"skill_id":"café-日本"}"#,
            "{}",
            None,
            None,
            None,
        ),
        biz(
            "b01",
            "project.created",
            "2026-03-01T10:00:09Z",
            r#"{"project_id":"trace-p","task_id":"t-b","tool_id":"tl"}"#,
            r#"{"name":"P"}"#,
            Some("col-p"),
        ),
        biz(
            "b02",
            "work_order.created",
            "2026-03-01T10:00:10Z",
            r#"{"adapter_id":"ad-1","work_order_id":"w-t"}"#,
            "{}",
            None,
        ),
        biz(
            "b03",
            "task.created",
            "2026-03-01T10:00:11Z",
            "oops",
            r#"{"exit_code":"2"}"#,
            None,
        ),
        // A token count that is not a number reads as NULL, not as an error.
        ai(
            "a10",
            "token.consumed",
            "2026-03-01T10:00:12Z",
            "{}",
            r#"{"input_tokens":"abc","output_tokens":3}"#,
            None,
            None,
            None,
        ),
    ];
    let late = vec![
        // Older than everything already derived: an incremental derive must still take it.
        ai(
            "a09",
            "token.consumed",
            "2026-02-01T00:00:00Z",
            "{}",
            r#"{"input_tokens":1,"output_tokens":1}"#,
            Some("p-2"),
            None,
            None,
        ),
        biz(
            "b04",
            "work_order.started",
            "2026-03-02T10:00:00Z",
            r#"{"work_order_id":"w-9"}"#,
            "{}",
            Some("p-2"),
        ),
    ];
    vec![
        json!({"sql": first}),
        json!({"derive": {"full": false}}),
        json!({"derive": {"full": false}}),
        json!({"sql": late}),
        json!({"derive": {"full": false}}),
        // Deleted from the authority: an incremental derive keeps the fact, a rebuild drops it.
        json!({"sql": [["DELETE FROM ai_canonical_events WHERE event_id = 'a08'", []]]}),
        json!({"derive": {"full": false}}),
        json!({"derive": {"full": true}}),
    ]
}

fn dump(conn: &duckdb::Connection) -> Value {
    let mut out = serde_json::Map::new();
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
        out.insert((*table).to_string(), Value::Array(rows));
    }
    let mut stmt = conn
        .prepare(
            "SELECT table_name, table_type FROM information_schema.tables \
             WHERE table_schema = 'main'",
        )
        .unwrap();
    let mut objects: Vec<Value> = stmt
        .query_map([], |r| {
            Ok(json!([r.get::<_, String>(0)?, r.get::<_, String>(1)?]))
        })
        .unwrap()
        .map(Result::unwrap)
        .collect();
    objects.sort_by_key(|v| v.to_string());
    out.insert("_objects".into(), Value::Array(objects));
    Value::Object(out)
}

/// The freshness stamp is a clock reading; its presence is what is compared.
fn normalise(dump: &mut Value) {
    for row in dump["_aggregate_meta"].as_array_mut().unwrap() {
        assert_eq!(row[0], "last_aggregated_at");
        row[1] = json!("<stamp>");
    }
}

#[test]
fn events_fact_and_views_match_python() {
    let dir = tempfile::tempdir().unwrap();
    let rs_home = dir.path().join("rs/state");
    std::fs::create_dir_all(&rs_home).unwrap();
    let rs_db = rs_home.join("studio.db");
    rust_bootstrap(&rs_db);
    let steps = plan();
    let want = golden(
        env!("CARGO_MANIFEST_DIR"),
        "events_fact",
        &json!({"plan": steps, "dumps": DUMPS}),
        |py| {
            let py_home = dir.path().join("py/state");
            std::fs::create_dir_all(&py_home).unwrap();
            let py_db = py_home.join("studio.db");
            py.bootstrap(&py_db);
            let plan_file = dir.path().join("plan.json");
            std::fs::write(&plan_file, serde_json::to_vec(&steps).unwrap()).unwrap();
            let dumps = serde_json::to_string(&DUMPS).unwrap();
            let mut out: Vec<Value> = serde_json::from_str(&py.run(
                PY_RUN,
                &[plan_file.to_str().unwrap(), py_db.to_str().unwrap(), &dumps],
            ))
            .unwrap();
            for step in &mut out {
                if !step.is_null() {
                    normalise(&mut step["dump"]);
                }
            }
            json!(out)
        },
    );
    let want = want.as_array().unwrap();

    let duck = duckdb::Connection::open(rs_home.join("aggregate_metrics.db")).unwrap();
    ds_analytics::ensure_schema(&duck).unwrap();
    let mut derives = 0;
    for (i, step) in steps.iter().enumerate() {
        if let Some(statements) = step.get("sql") {
            let conn = rusqlite::Connection::open(&rs_db).unwrap();
            for s in statements.as_array().unwrap() {
                let params: Vec<Option<String>> = s[1]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|v| v.as_str().map(String::from))
                    .collect();
                conn.execute(s[0].as_str().unwrap(), rusqlite::params_from_iter(params))
                    .unwrap();
            }
            assert!(want[i].is_null());
            continue;
        }
        derives += 1;
        let full = step["derive"]["full"].as_bool().unwrap();
        let added =
            ds_analytics::derive_events_fact(&duck, &rs_db, full, "2026-03-03T00:00:00+00:00")
                .unwrap();
        assert_eq!(json!(added), want[i]["added"], "step {i}: rows added");
        let mut got = dump(&duck);
        normalise(&mut got);
        let expect = &want[i]["dump"];
        for key in expect.as_object().unwrap().keys() {
            assert_same(&got[key], &expect[key], &format!("step {i}: {key}"));
        }
    }
    assert_eq!(derives, 5);
    // The scenario has to reach what it exists to cover.
    let last = &want[want.len() - 1]["dump"];
    assert!(last["events_fact"].as_array().unwrap().len() >= 12);
    assert!(!last["token_usage_records"].as_array().unwrap().is_empty());
    assert!(!last["hook_executions"].as_array().unwrap().is_empty());
    assert!(!last["validation_failures"].as_array().unwrap().is_empty());
    assert!(!last["raw_sessions"].as_array().unwrap().is_empty());
}

/// `analytics_ddl.json` is generated from the Python store and is what the port runs; it is not a
/// recorded answer. `DS_GOLDEN=check` regenerates it from the live Python and requires the
/// checked-in file to match; `rust/tools/regen-golden.sh` rewrites it in `record` mode.
#[test]
fn analytics_ddl_json_matches_the_python_store() {
    let checked_in = include_str!("../analytics_ddl.json").replace("\r\n", "\n");
    let ddl: Value = serde_json::from_str(&checked_in).unwrap();
    for key in [
        "rollup_tables_ddl",
        "events_fact_ddl",
        "projection_views_ddl",
        "fact_dims",
        "findings_current_status_sql",
        "pricing",
    ] {
        assert!(!ddl[key].is_null(), "analytics_ddl.json lacks {key}");
    }
    when_checking(|py| {
        let fresh = py
            .script(
                "rust/ds-analytics/tools/gen_analytics_ddl.py",
                &["--stdout"],
            )
            .replace("\r\n", "\n");
        assert_eq!(
            checked_in, fresh,
            "analytics_ddl.json is stale: run `rust/tools/regen-golden.sh`"
        );
    });
}

const STORE_CASES: [(&str, Option<&[u8]>); 5] = [
    ("absent", None),
    ("empty", Some(b"")),
    ("sqlite", Some(b"SQLite format 3\0rest of a sqlite header")),
    ("duckdb", Some(b"\0\0\0\0\0\0\0\0DUCK\x40\0\0\0\0\0\0")),
    ("garbage", Some(b"this is not any database at all")),
];

const PY_STORE_CHECK: &str = r#"
import sys
from pathlib import Path
from core.analytics.duckdb_store import _ensure_native_duckdb
p = Path(sys.argv[1])
try:
    _ensure_native_duckdb(p)
    print("ok", p.exists())
except Exception as exc:
    print("refused", p.exists())
"#;

#[test]
fn native_store_check_matches_python() {
    let hex = |b: &[u8]| b.iter().map(|x| format!("{x:02x}")).collect::<String>();
    let cases: Vec<Value> = STORE_CASES
        .iter()
        .map(|(name, bytes)| json!([name, bytes.map(hex)]))
        .collect();
    let want = golden(
        env!("CARGO_MANIFEST_DIR"),
        "native_store_check",
        &json!({"cases": cases, "code": PY_STORE_CHECK}),
        |py| {
            let mut out = serde_json::Map::new();
            for (name, bytes) in STORE_CASES {
                let dir = tempfile::tempdir().unwrap();
                let a = dir.path().join("py.db");
                if let Some(bytes) = bytes {
                    std::fs::write(&a, bytes).unwrap();
                }
                let said = py.run(PY_STORE_CHECK, &[a.to_str().unwrap()]);
                let said = said
                    .trim()
                    .replace("True", "true")
                    .replace("False", "false");
                out.insert(name.to_string(), json!(said));
            }
            Value::Object(out)
        },
    );
    for (name, bytes) in STORE_CASES {
        let dir = tempfile::tempdir().unwrap();
        let b = dir.path().join("rs.db");
        if let Some(bytes) = bytes {
            std::fs::write(&b, bytes).unwrap();
        }
        let got = match ds_analytics::ensure_native_duckdb(&b) {
            Ok(()) => format!("ok {}", b.exists()),
            Err(_) => format!("refused {}", b.exists()),
        };
        assert_eq!(json!(got), want[name], "case {name}");
    }
}
