//! Parity between the Python `ds work-order` status and ordering commands and this crate:
//! `block`, `unblock`, `review`, `pushed`, `ci-failed`, `set-order`, `add-dep` and `remove-dep`.
//!
//! Each scenario seeds a fresh home, runs the doors on a pinned clock with pinned ids, and after
//! each one compares the printed document, the exit code, the rows the door touches and the
//! spool with what the Python code did (recorded once in `tests/golden/` by
//! `rust/tools/regen-golden.sh`; see `ds-golden`).

mod common;

use common::{check, seed_project, sql_step, DoorRun, Home};
use ds_doors::{ordering, status, DoorError, Env};
use serde_json::{json, Value};

fn door(env: &Env, _h: &Home, step: &Value) -> Result<DoorRun, DoorError> {
    let wo = step["wo"].as_str().unwrap_or("");
    let doc = match step["name"].as_str().unwrap() {
        "block" => status::block_work_order(env, wo, step["reason"].as_str().unwrap_or(""))?,
        "unblock" => status::unblock_work_order(env, wo)?,
        "review" => status::advance_work_order(env, wo, "in_review", step["note"].as_str())?,
        "pushed" => status::advance_work_order(env, wo, "pushed", step["note"].as_str())?,
        "ci-failed" => status::advance_work_order(env, wo, "ci_issues", step["note"].as_str())?,
        "set-order" => ordering::set_sequence_order(env, wo, step["order"].as_i64().unwrap())?,
        "add-dep" => ordering::add_dependency(env, wo, step["dep"].as_str().unwrap())?,
        "remove-dep" => ordering::remove_dependency(env, wo, step["dep"].as_str().unwrap())?,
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

/// A work order at `status`; `from` is the phase it was blocked from, when it is blocked.
fn work_order(id: &str, status: &str, from: Option<&str>) -> Value {
    sql_step(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, \
         status, created_at, description, work_order_type, updated_at, last_updated_at, \
         blocked_from_status) VALUES (?, 'p1', 'm-p1', ?, ?, ?, 'a work order', 'feature', ?, ?, ?)",
        vec![
            json!(id),
            json!(format!("Work order {id}")),
            json!(status),
            json!("2029-12-02T00:00:00+00:00"),
            json!("2029-12-02T00:00:00+00:00"),
            json!("2029-12-02 00:00:00"),
            from.map(|f| json!(f)).unwrap_or(Value::Null),
        ],
    )
}

fn seeded(steps: Vec<Value>) -> Value {
    let mut all = seed_project("p1", None);
    all.extend(steps);
    json!({"steps": all})
}

#[test]
fn block_and_unblock_remember_the_phase() {
    let weird = "needs 'quotes', \"double\", a backslash \\ and \u{e9} \u{1F600}";
    let scenario = seeded(vec![
        work_order("w-created", "created", None),
        work_order("w-progress", "in_progress", None),
        work_order("w-pushed", "pushed", None),
        work_order("w-ci", "ci_issues", None),
        work_order("w-closed", "closed", None),
        work_order("w-cancelled", "cancelled", None),
        // blocked before migration 158 recorded the phase: unblock goes to in_progress
        work_order("w-legacy", "blocked", None),
        // blocked from in_review: unblock returns there, not to in_progress
        work_order("w-odd", "blocked", Some("in_review")),
        with(step("block", 1, "nope"), "reason", json!("r")),
        with(step("block", 2, "w-closed"), "reason", json!("r")),
        with(step("block", 3, "w-cancelled"), "reason", json!("r")),
        with(
            step("block", 4, "w-created"),
            "reason",
            json!("waiting on the design"),
        ),
        with(step("block", 5, "w-created"), "reason", json!("again")),
        step("unblock", 6, "w-created"),
        step("unblock", 7, "w-created"),
        with(step("block", 8, "w-progress"), "reason", json!("")),
        step("unblock", 9, "w-progress"),
        with(step("block", 10, "w-pushed"), "reason", json!(weird)),
        step("unblock", 11, "w-pushed"),
        with(
            step("block", 12, "w-ci"),
            "reason",
            json!("main is red twice"),
        ),
        step("unblock", 13, "w-ci"),
        step("unblock", 14, "w-legacy"),
        step("unblock", 15, "w-odd"),
        step("unblock", 16, "nope"),
        step("unblock", 17, "w-closed"),
    ]);
    check("status_block_unblock", &scenario, door);
}

#[test]
fn advancing_runs_the_phases_in_order() {
    let scenario = seeded(vec![
        work_order("w-created", "created", None),
        work_order("w-progress", "in_progress", None),
        work_order("w-review", "in_review", None),
        work_order("w-pushed", "pushed", None),
        work_order("w-blocked", "blocked", Some("pushed")),
        work_order("w-closed", "closed", None),
        step("review", 1, "nope"),
        step("review", 2, "w-created"),
        step("pushed", 3, "w-created"),
        step("ci-failed", 4, "w-created"),
        with(
            step("review", 5, "w-progress"),
            "note",
            json!("handing over"),
        ),
        step("review", 6, "w-progress"),
        step("pushed", 7, "w-progress"),
        with(step("pushed", 8, "w-review"), "note", json!("")),
        with(
            step("pushed", 9, "w-review"),
            "note",
            json!("PR #12 on feat/x"),
        ),
        step("review", 10, "w-review"),
        with(
            step("ci-failed", 11, "w-pushed"),
            "note",
            json!("run 4421: unit shard 3"),
        ),
        step("ci-failed", 12, "w-pushed"),
        step("pushed", 13, "w-pushed"),
        step("review", 14, "w-blocked"),
        step("pushed", 15, "w-blocked"),
        step("review", 16, "w-closed"),
        step("ci-failed", 17, "w-closed"),
        // from ci_issues the next phase is closed only, so neither of these is allowed
        step("review", 18, "w-pushed"),
        step("pushed", 19, "w-pushed"),
    ]);
    check("status_advance", &scenario, door);
}

fn dependency(wo: &str, on: &str) -> Value {
    sql_step(
        "INSERT INTO work_order_dependencies (work_order_id, depends_on_id, created_at) \
         VALUES (?, ?, '2029-12-02T00:00:00+00:00')",
        vec![json!(wo), json!(on)],
    )
}

#[test]
fn ordering_and_dependencies() {
    let scenario = seeded(vec![
        work_order("w1", "created", None),
        work_order("w2", "in_progress", None),
        work_order("w3", "closed", None),
        work_order("it's", "created", None),
        dependency("w2", "w3"),
        with(step("set-order", 1, "nope"), "order", json!(10)),
        with(step("set-order", 2, "it's"), "order", json!(10)),
        with(step("set-order", 3, "w1"), "order", json!(20)),
        with(step("set-order", 4, "w1"), "order", json!(0)),
        with(step("set-order", 5, "w1"), "order", json!(-30)),
        with(
            step("set-order", 6, "w3"),
            "order",
            json!(4611686018427387904_i64),
        ),
        with(step("add-dep", 7, "w1"), "dep", json!("w1")),
        with(step("add-dep", 8, "nope"), "dep", json!("w1")),
        with(step("add-dep", 9, "it's"), "dep", json!("nope")),
        with(step("add-dep", 10, "w1"), "dep", json!("w2")),
        with(step("add-dep", 11, "w1"), "dep", json!("w2")),
        with(step("add-dep", 12, "w2"), "dep", json!("w3")),
        with(step("add-dep", 13, "w1"), "dep", json!("it's")),
        with(step("remove-dep", 14, "w1"), "dep", json!("w2")),
        with(step("remove-dep", 15, "w1"), "dep", json!("w2")),
        with(step("remove-dep", 16, "nope"), "dep", json!("w2")),
        with(step("remove-dep", 17, "w1"), "dep", json!("never-added")),
        with(step("remove-dep", 18, "w2"), "dep", json!("w3")),
        // an id with an apostrophe is quoted the way Python's repr quotes it
        with(step("set-order", 19, "no'pe"), "order", json!(1)),
        with(step("add-dep", 20, "w1"), "dep", json!("no'pe")),
    ]);
    check("ordering", &scenario, door);
}

#[test]
fn a_missing_database_is_a_refusal_not_a_creation() {
    let h = common::new_home();
    std::fs::remove_file(h.db()).unwrap();
    let env = common::port_env(&h);
    for result in [
        status::block_work_order(&env, "w", "r"),
        status::unblock_work_order(&env, "w"),
        status::advance_work_order(&env, "w", "pushed", None),
        ordering::set_sequence_order(&env, "w", 1),
        ordering::add_dependency(&env, "w", "x"),
        ordering::remove_dependency(&env, "w", "x"),
    ] {
        assert!(result.is_err(), "{result:?}");
    }
    assert!(!h.db().exists(), "no door creates the authority");
}

#[test]
fn a_spool_that_cannot_be_written_is_reported_on_advance_and_swallowed_elsewhere() {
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
    let advanced = status::advance_work_order(&env, "w1", "in_review", None).unwrap();
    assert_eq!(advanced["ok"], json!(true));
    assert!(advanced["event_write_error"].is_string(), "{advanced}");
    let blocked = status::block_work_order(&env, "w1", "why").unwrap();
    assert_eq!(blocked["ok"], json!(true));
    assert!(blocked.get("event_write_error").is_none());
    let status: String = rusqlite::Connection::open(h.db())
        .unwrap()
        .query_row(
            "SELECT status FROM business_work_orders WHERE work_order_id = 'w1'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(status, "blocked", "the row is written before the event");
}
