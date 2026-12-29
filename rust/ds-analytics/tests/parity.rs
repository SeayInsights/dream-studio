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

// ---------------------------------------------------------------------------------------------
// What the analytics store ANSWERS, frozen (work order A1, step 1 of the rollup design).
//
// `events_fact_and_views_match_python` freezes the rows. This freezes the questions a chart asks
// of them: cost and tokens by day, project, model and work order; sessions by day, project and
// outcome; hook health by day; validation failures by day; event volume by day and dimension.
// A later step that replaces the store with something else has to reproduce these answers; the
// fixtures are recorded from Python's DuckDB store as it is today, over two histories:
//
//   * the scripted history of `plan()` (malformed trace, column over trace, late and deleted
//     events, rebuild), and
//   * a seeded synthetic history (`synthetic_plan()`, a fixed generator, no clock, no random
//     source) of a few hundred events over six days that spells every number a payload can hold:
//     integers, numeric strings, floats, null, negatives, past the signed 64-bit range, padded,
//     exponent, hexadecimal, boolean, empty and not a number at all.
//
// The sixth question of the design (findings by project, severity and day; rule fire counts;
// trends; patterns) is answered by `run_aggregation`, frozen by the `aggregate_*` fixtures of
// `tests/aggregate.rs`.
// ---------------------------------------------------------------------------------------------

/// The charts' questions, as DuckDB SQL over the views and `events_fact`.
const VIZ_QUERIES: &[(&str, &str)] = &[
    (
        "cost_by_day_project_model",
        "SELECT substr(created_at, 1, 10) AS day, COALESCE(project_id, '') AS project_id, \
         COALESCE(lower(trim(model_id)), '') AS model, count(*) AS events, \
         sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens, \
         sum(cached_tokens) AS cache_write_tokens, sum(cache_read_tokens) AS cache_read_tokens, \
         sum(total_tokens) AS total_tokens, round(sum(estimated_cost), 9) AS estimated_cost, \
         count(estimated_cost) AS priced_events \
         FROM token_usage_records GROUP BY ALL",
    ),
    (
        "tokens_by_day_project_work_order",
        "SELECT substr(event_timestamp, 1, 10) AS day, COALESCE(project_id, '') AS project_id, \
         COALESCE(work_order_id, '') AS work_order_id, count(*) AS events, \
         sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens \
         FROM events_fact WHERE event_type LIKE 'token%' GROUP BY ALL",
    ),
    (
        "sessions_by_day_project_outcome",
        "SELECT substr(started_at, 1, 10) AS day, COALESCE(project_id, '') AS project_id, \
         COALESCE(outcome, '') AS outcome, count(*) AS sessions, count(ended_at) AS closed, \
         sum(duration_s) AS duration_s, sum(tasks_completed) AS tasks_completed, \
         sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens \
         FROM raw_sessions GROUP BY ALL",
    ),
    (
        "hook_health_by_day_hook",
        "SELECT substr(started_at, 1, 10) AS day, COALESCE(hook_name, '') AS hook_name, \
         count(*) AS runs, \
         sum(CASE WHEN COALESCE(exit_code, 0) <> 0 THEN 1 ELSE 0 END) AS failures, \
         sum(duration_ms) AS duration_ms_sum, max(duration_ms) AS duration_ms_max, \
         sum(cpu_time_ms) AS cpu_time_ms, round(sum(memory_mb), 9) AS memory_mb \
         FROM hook_executions GROUP BY ALL",
    ),
    (
        "validation_failures_by_day_event",
        "SELECT substr(attempted_at, 1, 10) AS day, COALESCE(attempted_event, '') AS attempted, \
         count(*) AS failures FROM validation_failures GROUP BY ALL",
    ),
    (
        "event_volume_by_day_dimensions",
        "SELECT substr(event_timestamp, 1, 10) AS day, source, event_type, \
         COALESCE(project_id, '') AS project_id, COALESCE(skill_id, '') AS skill_id, \
         COALESCE(workflow_id, '') AS workflow_id, COALESCE(agent_id, '') AS agent_id, \
         count(*) AS events, \
         sum(CASE WHEN severity IN ('error', 'critical') THEN 1 ELSE 0 END) AS errors \
         FROM events_fact GROUP BY ALL",
    ),
];

const PY_QUERIES_RUN: &str = r#"
import json, sqlite3, sys
from pathlib import Path
from core.analytics.duckdb_store import connect_analytics, derive_events_fact, ensure_analytics_schema
plan = json.load(open(sys.argv[1], encoding='utf-8'))
studio = sys.argv[2]
queries = json.loads(sys.argv[3])
conn = connect_analytics(Path(studio).parent / "aggregate_metrics.db", read_only=False)
ensure_analytics_schema(conn)

def answers():
    return {
        name: [list(r) for r in conn.execute(
            f"SELECT COLUMNS(*)::VARCHAR FROM ({sql}) q ORDER BY ALL").fetchall()]
        for name, sql in queries
    }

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
        results.append({"added": added, "answers": answers()})
print(json.dumps(results))
"#;

#[allow(clippy::too_many_arguments)]
fn ai_severity(
    id: &str,
    ty: &str,
    ts: &str,
    trace: &str,
    payload: &str,
    project: Option<&str>,
    session: Option<&str>,
    model: Option<&str>,
    severity: &str,
) -> Value {
    let mut row = ai(id, ty, ts, trace, payload, project, session, model);
    row[1][8] = json!(severity);
    row
}

/// A fixed generator (a linear congruential sequence), so the history is the same everywhere.
struct Seq(u64);

impl Seq {
    fn next(&mut self, below: usize) -> usize {
        self.0 = self
            .0
            .wrapping_mul(6364136223846793005)
            .wrapping_add(1442695040888963407);
        ((self.0 >> 33) as usize) % below
    }
    fn pick<'a, T>(&mut self, items: &'a [T]) -> &'a T {
        &items[self.next(items.len())]
    }
}

/// Every way a payload spells a count. (Not `i64::MAX`: summing two of those is an overflow error in
/// the store's own `sum`, a property of the question rather than of what the store holds.)
const NUMBER_SPELLINGS: &[&str] = &[
    "100",
    r#""250""#,
    "12.7",
    r#""12.7""#,
    "null",
    "-5",
    r#""-7""#,
    "99999999999999999999",
    r#""99999999999999999999""#,
    r#"" 5 ""#,
    r#""1e3""#,
    "1e3",
    r#""abc""#,
    r#""""#,
    "true",
    r#""0x10""#,
    "9007199254740993",
    r#""9223372036854775808""#,
    "0",
    r#""+3""#,
    "2.5e0",
    "-0",
];

fn timestamp(day: usize, tick: usize) -> String {
    format!(
        "2026-03-{:02}T{:02}:{:02}:{:02}Z",
        1 + day,
        tick / 3600 % 24,
        tick / 60 % 60,
        tick % 60
    )
}

fn synthetic_plan() -> Vec<Value> {
    // Named, not read from the price table, so that adding a rate does not change the scenario.
    let mut models: Vec<String> = Vec::new();
    for m in [
        "claude-opus-4-8",
        "claude-haiku-4-5",
        "claude-sonnet-4-6",
        "claude-fable-5",
    ] {
        models.push(m.to_string());
        models.push(format!("{m}-20260101"));
        models.push(format!("  {}  ", m.to_uppercase()));
    }
    models.push("unpriced-model".into());
    let projects = ["p-a", "p-b", "p-c"];
    let work_orders = ["w-1", "w-2", "w-3", "w-4"];
    let mut rng = Seq(20260301);
    let mut events: Vec<Value> = Vec::new();
    let mut n = 0usize;
    let mut id = |prefix: &str| {
        n += 1;
        format!("{prefix}{n:04}")
    };

    // Token events: the model in the column, in the payload, or nowhere; the dimensions in the
    // column, in the trace, or nowhere; every count spelled every way.
    for i in 0..120 {
        let model = rng.pick(&models).clone();
        let project = *rng.pick(&projects);
        let wo = *rng.pick(&work_orders);
        let inp = rng.pick(NUMBER_SPELLINGS);
        let out = rng.pick(NUMBER_SPELLINGS);
        let cw = rng.pick(NUMBER_SPELLINGS);
        let cr = rng.pick(NUMBER_SPELLINGS);
        let payload = match i % 3 {
            0 => format!(
                r#"{{"input_tokens":{inp},"output_tokens":{out},"cache_creation_input_tokens":{cw},"cache_read_input_tokens":{cr},"provider":"anthropic","cost_status":"estimated"}}"#
            ),
            1 => format!(
                r#"{{"input_tokens":{inp},"output_tokens":{out},"model":"{}","cache_creation_input_tokens":{cw},"cache_read_input_tokens":{cr}}}"#,
                model.replace('"', "")
            ),
            _ => format!(r#"{{"input_tokens":{inp},"output_tokens":{out}}}"#),
        };
        let trace = match i % 4 {
            0 => format!(
                r#"{{"work_order_id":"{wo}","project_id":"{project}","agent_id":"ag-{}"}}"#,
                i % 3
            ),
            1 => format!(r#"{{"work_order_id":"{wo}"}}"#),
            2 => "{}".to_string(),
            _ => "not json".to_string(),
        };
        events.push(ai_severity(
            &id("t"),
            "token.consumed",
            &timestamp(rng.next(6), rng.next(86400)),
            &trace,
            &payload,
            (i % 5 != 0).then_some(project),
            Some(&format!("s-{}", i % 9)),
            (i % 3 != 1).then_some(model.as_str()),
            if i % 17 == 0 { "error" } else { "info" },
        ));
    }
    // Sessions: recorded once or twice (the first wins), closed none, once or twice (the last wins).
    for s in 0..24 {
        let project = *rng.pick(&projects);
        let day = rng.next(6);
        let start = rng.next(80000);
        for rec in 0..(1 + s % 2) {
            events.push(ai(
                &id("sr"),
                "system.session.recorded",
                &timestamp(day, start + rec * 7),
                "{}",
                &format!(
                    r#"{{"session_id":"sess-{s}","project_id":"{project}","topic":"t{rec}","pipeline_phase":"build","input_tokens":{}}}"#,
                    rng.pick(NUMBER_SPELLINGS)
                ),
                None,
                None,
                None,
            ));
        }
        for close in 0..(s % 3) {
            events.push(ai(
                &id("sc"),
                "system.session.closed",
                &timestamp(day, start + 600 + close * 11),
                "{}",
                &format!(
                    r#"{{"session_id":"sess-{s}","duration_s":{},"tasks_completed":{},"outcome":"{}"}}"#,
                    rng.pick(NUMBER_SPELLINGS),
                    rng.pick(NUMBER_SPELLINGS),
                    rng.pick(&["success", "failed", "abandoned"])
                ),
                None,
                None,
                None,
            ));
        }
    }
    // Hook executions and validation failures.
    for h in 0..40 {
        let day = rng.next(6);
        let at = timestamp(day, rng.next(86400));
        events.push(ai(
            &id("h"),
            "system.hook.execution.logged",
            &at,
            "{}",
            &format!(
                r#"{{"hook_name":"{}","hook_type":"git","started_at":"{at}","duration_ms":{},"exit_code":{},"status":"{}","cpu_time_ms":{},"memory_mb":{}}}"#,
                rng.pick(&["pre-push", "post-commit", "session-start"]),
                rng.pick(NUMBER_SPELLINGS),
                rng.pick(&["0", "1", r#""2""#, "null", r#""x""#]),
                if h % 4 == 0 { "failed" } else { "passed" },
                rng.pick(NUMBER_SPELLINGS),
                rng.pick(NUMBER_SPELLINGS),
            ),
            None,
            None,
            None,
        ));
    }
    for _ in 0..15 {
        events.push(ai(
            &id("v"),
            "event.validation.failed",
            &timestamp(rng.next(6), rng.next(86400)),
            "{}",
            &format!(
                r#"{{"invalid_event_type":"{}","errors":["bad"]}}"#,
                rng.pick(&["nope.one", "nope.two", "nope.three"])
            ),
            None,
            None,
            None,
        ));
    }
    // Other events carrying dimensions in the trace and in the columns.
    for k in 0..30 {
        let project = *rng.pick(&projects);
        events.push(ai(
            &id("o"),
            rng.pick(&["skill.invoked", "workflow.started", "agent.dispatched"]),
            &timestamp(rng.next(6), rng.next(86400)),
            &format!(
                r#"{{"skill_id":"sk-{}","workflow_id":"wf-{}","agent_id":"ag-{}"}}"#,
                k % 4,
                k % 3,
                k % 2
            ),
            "{}",
            (k % 2 == 0).then_some(project),
            None,
            None,
        ));
    }
    for _ in 0..20 {
        let project = *rng.pick(&projects);
        events.push(biz(
            &id("b"),
            rng.pick(&["task.created", "work_order.started", "milestone.completed"]),
            &timestamp(rng.next(6), rng.next(86400)),
            &format!(r#"{{"work_order_id":"{}"}}"#, rng.pick(&work_orders)),
            "{}",
            Some(project),
        ));
    }

    // Arrival order is not generation order, and a third arrives after the first derive, so some
    // of what the second derive takes is older than what the first took.
    for i in (1..events.len()).rev() {
        let j = rng.next(i + 1);
        events.swap(i, j);
    }
    let late: Vec<Value> = events.split_off(events.len() * 2 / 3);
    vec![
        json!({"sql": events}),
        json!({"derive": {"full": false}}),
        json!({"sql": late}),
        json!({"derive": {"full": false}}),
        json!({"derive": {"full": true}}),
    ]
}

fn answers(conn: &duckdb::Connection) -> Value {
    let mut out = serde_json::Map::new();
    for (name, sql) in VIZ_QUERIES {
        let mut stmt = conn
            .prepare(&format!(
                "SELECT COLUMNS(*)::VARCHAR FROM ({sql}) q ORDER BY ALL"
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
        out.insert((*name).to_string(), Value::Array(rows));
    }
    Value::Object(out)
}

/// Replay `steps` through the port and compare the answers to every question after each derive.
/// Returns the recorded answers of the last derive.
fn replay_answers(name: &str, steps: &[Value]) -> Value {
    let dir = tempfile::tempdir().unwrap();
    let rs_home = dir.path().join("rs/state");
    std::fs::create_dir_all(&rs_home).unwrap();
    let rs_db = rs_home.join("studio.db");
    rust_bootstrap(&rs_db);
    let want = golden(
        env!("CARGO_MANIFEST_DIR"),
        name,
        &json!({"plan": steps, "queries": VIZ_QUERIES}),
        |py| {
            let py_home = dir.path().join("py/state");
            std::fs::create_dir_all(&py_home).unwrap();
            let py_db = py_home.join("studio.db");
            py.bootstrap(&py_db);
            let plan_file = dir.path().join("plan.json");
            std::fs::write(&plan_file, serde_json::to_vec(steps).unwrap()).unwrap();
            let queries = serde_json::to_string(&VIZ_QUERIES).unwrap();
            py.run(
                PY_QUERIES_RUN,
                &[
                    plan_file.to_str().unwrap(),
                    py_db.to_str().unwrap(),
                    &queries,
                ],
            )
            .parse::<Value>()
            .unwrap()
        },
    );
    let want = want.as_array().unwrap();
    let duck = duckdb::Connection::open(rs_home.join("aggregate_metrics.db")).unwrap();
    ds_analytics::ensure_schema(&duck).unwrap();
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
        let full = step["derive"]["full"].as_bool().unwrap();
        let added =
            ds_analytics::derive_events_fact(&duck, &rs_db, full, "2026-03-09T00:00:00+00:00")
                .unwrap();
        assert_eq!(
            json!(added),
            want[i]["added"],
            "{name} step {i}: rows added"
        );
        assert_same(
            &answers(&duck),
            &want[i]["answers"],
            &format!("{name} step {i}"),
        );
    }
    want[want.len() - 1]["answers"].clone()
}

#[test]
fn analytics_outputs_match_the_frozen_goldens() {
    let scripted = replay_answers("viz_scripted", &plan());
    let synthetic = replay_answers("viz_synthetic", &synthetic_plan());
    // Each history has to reach every question, or the fixture freezes nothing about it.
    for (history, last) in [("scripted", &scripted), ("synthetic", &synthetic)] {
        for (name, _) in VIZ_QUERIES {
            assert!(
                !last[*name].as_array().unwrap().is_empty(),
                "{history} history gives no rows for {name}"
            );
        }
    }
    // The synthetic history is big enough to be a history and spells numbers every way: a
    // token count that did not parse reads as NULL, one that did is summed.
    let by_day = synthetic["cost_by_day_project_model"].as_array().unwrap();
    assert!(by_day.len() >= 40, "{} groups", by_day.len());
    let priced: i64 = by_day
        .iter()
        .map(|r| r[10].as_str().unwrap().parse::<i64>().unwrap())
        .sum();
    assert!(priced > 20, "{priced} priced token events");
    assert!(
        by_day.iter().any(|r| r[4].is_null()),
        "a group whose every input count read as NULL"
    );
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
