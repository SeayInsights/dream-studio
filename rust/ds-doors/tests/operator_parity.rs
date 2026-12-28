//! Parity between the Python `ds work-order delete` and `affirm-impact` commands and this crate.
//!
//! Each scenario seeds a fresh home, runs the doors on a pinned clock with pinned ids, and after
//! each one compares the printed document, the exit code, the rows the door touches (the work
//! order, its tasks, the artifacts) and the spool with what the Python code did (recorded once in
//! `tests/golden/` by `rust/tools/regen-golden.sh`; see `ds-golden`).

mod common;

use common::{check, seed_project, sql_step, DoorRun, Home};
use ds_doors::{delete, impact, DoorError, Env};
use serde_json::{json, Value};

fn door(env: &Env, _h: &Home, step: &Value) -> Result<DoorRun, DoorError> {
    let wo = step["wo"].as_str().unwrap_or("");
    let doc = match step["name"].as_str().unwrap() {
        "delete" => delete::delete_work_order(env, wo, step["reason"].as_str().unwrap_or(""))?,
        "affirm-impact" => {
            let touched: Vec<&str> = step["touched"]
                .as_array()
                .map(|a| a.iter().filter_map(Value::as_str).collect())
                .unwrap_or_default();
            impact::affirm_impact(env, wo, &touched, step["note"].as_str().unwrap_or(""))?
        }
        other => panic!("unknown door {other}"),
    };
    let code = if ds_doors::is_ok(&doc) { 0 } else { 1 };
    Ok((vec![doc], vec![], code))
}

fn at(n: u32) -> String {
    format!("2030-01-01T00:{:02}:{:02}+00:00", n / 60, n % 60)
}

fn step(name: &str, n: u32, wo: &str) -> Value {
    json!({"kind": "door", "name": name, "at": at(n), "wo": wo})
}

fn with(mut s: Value, key: &str, value: Value) -> Value {
    s[key] = value;
    s
}

fn work_order(id: &str, status: &str) -> Value {
    sql_step(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, \
         status, created_at, description, work_order_type, updated_at, last_updated_at) \
         VALUES (?, 'p1', 'm-p1', ?, ?, ?, 'a work order', 'feature', ?, ?)",
        vec![
            json!(id),
            json!(format!("Work order {id}")),
            json!(status),
            json!("2029-12-02T00:00:00+00:00"),
            json!("2029-12-02T00:00:00+00:00"),
            json!("2029-12-02 00:00:00"),
        ],
    )
}

/// A task (its project column is NOT NULL and a foreign key, so Python never falls back to the work order's).
fn task(id: &str, wo: &str, status: &str, project: Option<&str>) -> Value {
    sql_step(
        "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description, \
         status, created_at, updated_at, acceptance_criteria) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        vec![
            json!(id),
            json!(wo),
            json!(project.unwrap_or("")),
            json!(format!("Task {id}")),
            json!("a task"),
            json!(status),
            json!("2029-12-02T00:00:00+00:00"),
            json!("2029-12-02T00:00:00+00:00"),
            json!("it works"),
        ],
    )
}

fn seeded(steps: Vec<Value>) -> Value {
    let mut all = seed_project("p1", None);
    all.extend(steps);
    json!({"steps": all})
}

#[test]
fn deleting_a_work_order_deletes_its_tasks() {
    let why = "wrong repo: it's \"mine\" \\ \u{e9} \u{1F600}";
    let scenario = seeded(vec![
        work_order("w-created", "created"),
        work_order("w-progress", "in_progress"),
        work_order("w-closed", "closed"),
        work_order("w-blocked", "blocked"),
        work_order("w-empty", "created"),
        work_order("w-pad", "created"),
        task("t1", "w-progress", "pending", Some("p1")),
        task("t2", "w-progress", "in_progress", Some("p1")),
        task("t3", "w-progress", "done", Some("p1")),
        task("t4", "w-progress", "deleted", Some("p1")),
        task("t5", "w-closed", "done", Some("p1")),
        with(step("delete", 1, "nope"), "reason", json!("r")),
        with(step("delete", 2, "w-created"), "reason", json!("")),
        with(step("delete", 3, "w-created"), "reason", json!("  \t\n ")),
        with(step("delete", 4, "w-created"), "reason", json!(why)),
        with(step("delete", 5, "w-created"), "reason", json!("again")),
        with(
            step("delete", 6, "w-progress"),
            "reason",
            json!("  padded reason  "),
        ),
        with(
            step("delete", 7, "w-closed"),
            "reason",
            json!("closed in error"),
        ),
        with(step("delete", 8, "w-blocked"), "reason", json!("r")),
        with(
            step("delete", 9, "w-empty"),
            "reason",
            json!("\u{3000}full width\u{3000}"),
        ),
        with(step("delete", 10, "no'pe"), "reason", json!("r")),
    ]);
    check("operator_delete", &scenario, door);
}

#[test]
fn affirming_impact_records_the_checkboxes() {
    let scenario = seeded(vec![
        work_order("w1", "in_progress"),
        with(
            with(step("affirm-impact", 1, "w1"), "touched", json!([])),
            "note",
            json!(""),
        ),
        with(
            with(step("affirm-impact", 2, "w1"), "touched", json!(["auth"])),
            "note",
            json!("touches the session token"),
        ),
        with(
            with(
                step("affirm-impact", 3, "w1"),
                "touched",
                json!(["auth", "contract", "migration", "changelog"]),
            ),
            "note",
            json!("  padded \u{e9} \u{1F600}  "),
        ),
        with(
            with(
                step("affirm-impact", 4, "w1"),
                "touched",
                json!(["migration", "changelog"]),
            ),
            "note",
            json!("   "),
        ),
        // a work order that does not exist is not checked for
        with(
            with(
                step("affirm-impact", 5, "nope"),
                "touched",
                json!(["contract"]),
            ),
            "note",
            json!("x"),
        ),
        // with no artifact table Python reports the failure and exits 1
        sql_step("DROP TABLE business_work_order_artifacts", vec![]),
        with(
            with(step("affirm-impact", 6, "w1"), "touched", json!(["auth"])),
            "note",
            json!("n"),
        ),
    ]);
    check("operator_affirm_impact", &scenario, door);
}

#[test]
fn a_missing_database_is_a_refusal_not_a_creation() {
    let h = common::new_home();
    std::fs::remove_file(h.db()).unwrap();
    let env = common::port_env(&h);
    assert!(delete::delete_work_order(&env, "w", "r").is_err());
    assert!(impact::affirm_impact(&env, "w", &[], "").is_err());
    assert!(!h.db().exists(), "no door creates the authority");
}

#[test]
fn a_spool_that_cannot_be_written_is_reported_and_the_rows_stay_written() {
    let h = common::new_home();
    for statement in [
        "INSERT INTO business_projects (project_id, name, description, status, created_at, \
         updated_at) VALUES ('p1', 'P', 'd', 'active', 'x', 'x')",
        "INSERT INTO business_milestones (milestone_id, project_id, title, description, status, \
         created_at, updated_at, order_index) VALUES ('m-p1', 'p1', 't', 'd', 'pending', 'x', \
         'x', 1)",
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, \
         status, created_at, description, work_order_type, updated_at, last_updated_at) VALUES \
         ('w1', 'p1', 'm-p1', 't', 'in_progress', 'x', 'd', 'feature', 'x', 'x')",
    ] {
        rusqlite::Connection::open(h.db())
            .unwrap()
            .execute(statement, [])
            .unwrap();
    }
    // A file where the spool directory should be: every event write fails.
    std::fs::write(h.spool(), b"not a directory").unwrap();
    let env = common::port_env(&h);
    let deleted = delete::delete_work_order(&env, "w1", "why").unwrap();
    assert_eq!(deleted["ok"], json!(false), "{deleted}");
    assert!(deleted["event_write_error"].is_string(), "{deleted}");
    assert_eq!(deleted["status"], json!("deleted"));
    let conn = rusqlite::Connection::open(h.db()).unwrap();
    let status: String = conn
        .query_row(
            "SELECT status FROM business_work_orders WHERE work_order_id = 'w1'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(status, "deleted", "the rows are written before the events");
    let words: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM business_work_order_artifacts WHERE kind = 'operator_decision'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(words, 1);
}
