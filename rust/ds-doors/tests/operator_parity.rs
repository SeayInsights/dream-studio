//! Parity between the Python `ds work-order delete` and `affirm-impact` commands and this crate.
//!
//! Each scenario seeds a fresh home, runs the doors on a pinned clock with pinned ids, and after
//! each one compares the printed document, the exit code, the rows the door touches (the work
//! order, its tasks, the artifacts) and the spool with what the Python code did (recorded once in
//! `tests/golden/` by `rust/tools/regen-golden.sh`; see `ds-golden`).

mod common;

use common::{check, git_step, seed_project, sql_step, write_step, DoorRun, Home};
use ds_doors::{amend, carry, delete, impact, DoorError, Env};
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
        "amend-boundary" => amend::amend_module_boundary(
            env,
            wo,
            step["boundary"].as_str().unwrap_or(""),
            step["reason"].as_str().unwrap_or(""),
        )?,
        "carry-over" => {
            let tasks: Vec<String> = step["tasks"]
                .as_array()
                .map(|a| {
                    a.iter()
                        .filter_map(|t| t.as_str().map(String::from))
                        .collect()
                })
                .unwrap_or_default();
            let doc = carry::carry_over(
                env,
                wo,
                &tasks,
                step["reason"].as_str().unwrap_or(""),
                step["title"].as_str().unwrap_or(""),
            )?;
            let code = if ds_doors::is_ok(&doc) { 0 } else { 1 };
            let mut docs = vec![doc.clone()];
            if code == 0 {
                // each non-blank line of text, trimmed, as the reference records it
                docs.extend(
                    carry::closing_note(&doc)
                        .lines()
                        .map(str::trim)
                        .filter(|l| !l.is_empty())
                        .map(|l| json!(l)),
                );
            }
            return Ok((docs, vec![], code));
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

/// A work order in `project` whose description is `description`.
fn described(id: &str, project: &str, description: &str) -> Value {
    sql_step(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, \
         status, created_at, description, work_order_type, updated_at, last_updated_at) \
         VALUES (?, ?, ?, ?, 'in_progress', ?, ?, 'feature', ?, ?)",
        vec![
            json!(id),
            json!(project),
            json!(format!("m-{project}")),
            json!(format!("Work order {id}")),
            json!("2029-12-02T00:00:00+00:00"),
            json!(description),
            json!("2029-12-02T00:00:00+00:00"),
            json!("2029-12-02 00:00:00"),
        ],
    )
}

fn amend_step(n: u32, wo: &str, boundary: &str, reason: &str) -> Value {
    with(
        with(step("amend-boundary", n, wo), "boundary", json!(boundary)),
        "reason",
        json!(reason),
    )
}

const WHY: &str = "the scope grew to cover the new module";

#[test]
fn amending_a_boundary_replaces_the_clause() {
    let mut steps = seed_project("p1", Some("{ROOT}/proj"));
    steps.extend(seed_project("p3", Some("{ROOT}/proj/core/a.py")));
    steps.extend(seed_project("p4", Some("{ROOT}/box")));
    steps.extend(vec![
        write_step("proj/core/a.py", "x = 1\n"),
        write_step("proj/core/b.py", "y = 2\n"),
        write_step("proj/docs/readme.md", "# docs\n"),
        write_step("proj/my dir/f.txt", "f\n"),
        write_step("proj/tests/t.py", "def test(): pass\n"),
        write_step("proj/docs/caf\u{e9} menu.md", "menu\n"),
        git_step("box/r1", &["init", "-q"]),
        git_step("box/r2", &["init", "-q"]),
        write_step("box/r1/lib/x.py", "x\n"),
        write_step("box/r2/other/y.py", "y\n"),
        write_step("box/loose/z.py", "z\n"),
        described(
            "w1",
            "p1",
            "Do the thing.\n\nModule boundary: core/a.py, docs.",
        ),
        described("w2", "p1", "a work order with no clause"),
        described(
            "w3",
            "p1",
            "Intro. Module boundary: core/a.py. After the clause.",
        ),
        described("w4", "p4", "Box.\n\nModule boundary: lib/x.py."),
        described("w5", "p3", "Module boundary: core/a.py."),
        described("w6", "p1", ""),
        described(
            "w8",
            "p1",
            "Intro.\n\nModule boundary: core/a.py\nAfter the clause.",
        ),
        described(
            "w7",
            "p1",
            "Two clauses. Module boundary: docs.\nModule boundary: tests.",
        ),
        amend_step(1, "w1", "core/b.py", "short"),
        amend_step(2, "w1", "   ", WHY),
        amend_step(3, "nope", "core/b.py", WHY),
        amend_step(4, "w1", "core/zzz.py, core/a.py, nothere", WHY),
        amend_step(5, "w1", "core/a.py, tests", WHY),
        amend_step(6, "w1", "tests, core/a.py", WHY),
        amend_step(7, "w2", "docs, core", &format!("  {WHY}  ")),
        amend_step(8, "w1", ", ,  ,", WHY),
        amend_step(9, "w3", "docs/caf\u{e9} menu.md.", WHY),
        amend_step(10, "w1", "tests,  tests , core.", WHY),
        amend_step(11, "w4", "r1/lib/x.py, loose", WHY),
        amend_step(12, "w4", "lib/x.py, other/y.py", WHY),
        amend_step(13, "w4", "lib/x.py", WHY),
        amend_step(14, "w5", "core/a.py", WHY),
        amend_step(15, "w6", "docs", WHY),
        amend_step(16, "w7", "core/a.py", WHY),
        amend_step(17, "w1", "docs", &"\u{e9}".repeat(29)),
        amend_step(18, "w1", "docs", &"\u{e9}".repeat(30)),
        amend_step(19, "w8", "docs", WHY),
        amend_step(20, "w1", "my dir, core/b.py", WHY),
    ]);
    check("operator_amend_boundary", &json!({"steps": steps}), door);
}

fn seeded_home() -> common::Home {
    let h = common::new_home();
    let conn = rusqlite::Connection::open(h.db()).unwrap();
    for statement in [
        "INSERT INTO business_projects (project_id, name, description, status, created_at, \
         updated_at, project_path) VALUES ('p1', 'P', 'd', 'active', 'x', 'x', NULL)",
        "INSERT INTO business_milestones (milestone_id, project_id, title, description, status, \
         created_at, updated_at, order_index) VALUES ('m-p1', 'p1', 't', 'd', 'pending', 'x', \
         'x', 1)",
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, \
         status, created_at, description, work_order_type, updated_at, last_updated_at) VALUES \
         ('w1', 'p1', 'm-p1', 't', 'in_progress', 'x', 'Module boundary: a.', 'feature', 'x', 'x')",
    ] {
        conn.execute(statement, []).unwrap();
    }
    h
}

#[test]
fn a_project_with_no_path_or_a_bound_checkout_is_left_to_python() {
    let h = seeded_home();
    let env = common::port_env(&h);
    let err = amend::amend_module_boundary(&env, "w1", "b.py", WHY).unwrap_err();
    assert!(matches!(err, DoorError::Refused(_)), "{err}");

    let dir = h.root.join("proj");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("b.py"), b"x").unwrap();
    let conn = rusqlite::Connection::open(h.db()).unwrap();
    conn.execute(
        "UPDATE business_projects SET project_path = ? WHERE project_id = 'p1'",
        [dir.to_string_lossy().as_ref()],
    )
    .unwrap();
    conn.execute(
        "INSERT INTO business_work_order_artifacts (work_order_id, kind, instance_key, content, \
         created_at, updated_at) VALUES ('w1', 'report', 'checkout_binding_marker', '{}', 'x', 'x')",
        [],
    )
    .unwrap();
    let err = amend::amend_module_boundary(&env, "w1", "b.py", WHY).unwrap_err();
    assert!(matches!(err, DoorError::Refused(_)), "{err}");
    let kept: String = conn
        .query_row(
            "SELECT description FROM business_work_orders WHERE work_order_id = 'w1'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(kept, "Module boundary: a.", "nothing was written");
}

#[test]
fn a_spool_that_cannot_be_written_is_reported_and_the_row_is_still_rewritten() {
    let h = seeded_home();
    let dir = h.root.join("proj");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("b.py"), b"x").unwrap();
    rusqlite::Connection::open(h.db())
        .unwrap()
        .execute(
            "UPDATE business_projects SET project_path = ? WHERE project_id = 'p1'",
            [dir.to_string_lossy().as_ref()],
        )
        .unwrap();
    std::fs::write(h.spool(), b"not a directory").unwrap();
    let env = common::port_env(&h);
    let doc = amend::amend_module_boundary(&env, "w1", "b.py", WHY).unwrap();
    assert_eq!(doc["ok"], json!(true), "{doc}");
    assert_eq!(doc["event_emitted"], json!(false));
    assert!(doc["event_error"]
        .as_str()
        .unwrap()
        .starts_with("OSError: "));
    let conn = rusqlite::Connection::open(h.db()).unwrap();
    let text: String = conn
        .query_row(
            "SELECT description FROM business_work_orders WHERE work_order_id = 'w1'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(text, "Module boundary: b.py.");
}

fn carry_step(n: u32, wo: &str, tasks: &[&str], title: &str, reason: &str) -> Value {
    with(
        with(
            with(
                with(step("carry-over", n, wo), "tasks", json!(tasks)),
                "title",
                json!(title),
            ),
            "reason",
            json!(reason),
        ),
        "reason",
        json!(reason),
    )
}

const CARRY_WHY: &str = "the remaining tasks belong to the reporting rewrite";

/// A task with its own title, description and criterion (`None` stores NULL).
fn task_of(
    id: &str,
    wo: &str,
    status: &str,
    description: Option<&str>,
    criterion: Option<&str>,
) -> Value {
    sql_step(
        "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description, \
         status, created_at, updated_at, acceptance_criteria) VALUES (?, ?, 'p1', ?, ?, ?, ?, ?, ?)",
        vec![
            json!(id),
            json!(wo),
            json!(format!("Task {id} \u{e9}")),
            json!(description.unwrap_or("")),
            json!(status),
            json!("2029-12-02T00:00:00+00:00"),
            json!("2029-12-02T00:00:00+00:00"),
            criterion.map(|c| json!(c)).unwrap_or(Value::Null),
        ],
    )
}

#[test]
fn carrying_tasks_over_moves_them_and_records_the_split() {
    let scenario = seeded(vec![
        work_order("w1", "in_progress"),
        work_order("w2", "in_progress"),
        work_order("w3", "in_progress"),
        sql_step(
            "UPDATE business_work_orders SET work_order_type = 'documentation' \
             WHERE work_order_id IN ('w1', 'w2', 'w3')",
            vec![],
        ),
        task_of(
            "t1",
            "w1",
            "pending",
            Some("do the first thing"),
            Some("TEST-CHECK: tests/x.py::a"),
        ),
        task_of("t2", "w1", "in_progress", None, None),
        task_of("t3", "w1", "complete", Some("finished"), Some("it works")),
        task_of("t4", "w1", "deleted", Some("gone"), None),
        task_of(
            "t5",
            "w1",
            "pending",
            Some("fifth \u{1F600}"),
            Some("SQL-CHECK: SELECT 1"),
        ),
        task_of("t6", "w1", "pending", Some("sixth"), None),
        task_of("t7", "w1", "cancelled", Some("cancelled"), None),
        task_of("t8", "w1", "pending", Some("eighth"), Some("it works")),
        task_of("t9", "w2", "pending", Some("only one"), Some("it works")),
        task_of("t10", "w3", "pending", Some("a"), Some("it works")),
        task_of("t11", "w3", "pending", Some("b"), Some("it works")),
        carry_step(1, "w1", &["t1"], "Carried", "short"),
        carry_step(2, "nope", &["t1"], "Carried", CARRY_WHY),
        carry_step(3, "w1", &["t3"], "Carried", CARRY_WHY),
        carry_step(
            4,
            "w1",
            &["t1", "t3", "t4", "t7", "zz"],
            "Carried",
            CARRY_WHY,
        ),
        carry_step(5, "w2", &["t9"], "Carried", CARRY_WHY),
        carry_step(
            6,
            "w1",
            &["t1"],
            "Reporting rewrite",
            &format!("  {CARRY_WHY}  "),
        ),
        carry_step(7, "w1", &["t1"], "Again", CARRY_WHY),
        carry_step(
            8,
            "w1",
            &["t2", "t5", "t6"],
            "Reporting \u{e9} \u{1F600} 'two'",
            "caf\u{e9} \u{2014} the scope moved elsewhere",
        ),
        carry_step(9, "w1", &["t8", "t8"], "Duplicated", CARRY_WHY),
        carry_step(10, "w3", &["t10"], "Third", &"\u{e9}".repeat(19)),
        carry_step(11, "w3", &["t10"], "Third", &"\u{e9}".repeat(20)),
        // a record that lands on the original but is refused on the new work order
        sql_step(
            "CREATE TRIGGER refuse_new BEFORE INSERT ON business_work_order_artifacts \
             WHEN NEW.work_order_id NOT LIKE 'w%' BEGIN SELECT RAISE(ABORT, 'CHECK constraint \
             failed: test'); END",
            vec![],
        ),
        carry_step(14, "w1", &["t6"], "Half", CARRY_WHY),
        sql_step("DROP TRIGGER refuse_new", vec![]),
        // with no artifact table the split cannot be recorded
        sql_step("DROP TABLE business_work_order_artifacts", vec![]),
        carry_step(12, "w1", &["t6"], "No table", CARRY_WHY),
        carry_step(13, "w1", &[], "Empty", CARRY_WHY),
    ]);
    check("operator_carry_over", &scenario, door);
}

fn carry_home(work_order_type: &str) -> common::Home {
    let h = seeded_home();
    let conn = rusqlite::Connection::open(h.db()).unwrap();
    conn.execute(
        "UPDATE business_work_orders SET work_order_type = ? WHERE work_order_id = 'w1'",
        [work_order_type],
    )
    .unwrap();
    for id in ["t1", "t2", "t3"] {
        conn.execute(
            "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description, \
             status, created_at, updated_at, acceptance_criteria) VALUES (?, 'w1', 'p1', 'T', 'd', \
             'pending', 'x', 'x', 'it works')",
            [id],
        )
        .unwrap();
    }
    h
}

fn count(h: &common::Home, table: &str) -> i64 {
    rusqlite::Connection::open(h.db())
        .unwrap()
        .query_row(&format!("SELECT COUNT(*) FROM {table}"), [], |r| r.get(0))
        .unwrap()
}

#[test]
fn a_work_order_type_only_a_pack_can_declare_is_left_to_python_before_anything_is_written() {
    let h = carry_home("feature");
    let env = common::port_env(&h);
    let tasks = vec!["t1".to_string()];
    let err = carry::carry_over(&env, "w1", &tasks, CARRY_WHY, "Moved").unwrap_err();
    assert!(matches!(err, DoorError::Refused(_)), "{err}");
    assert_eq!(count(&h, "business_work_orders"), 1);
    assert_eq!(count(&h, "business_tasks"), 3);
    assert!(!h.spool().exists(), "no event was written");
}

/// With no writable spool every event is lost, and Python (checked by hand with the CLI on such a
/// home) still reports the carry as done, with the unrecorded deletions as a warning.
#[test]
fn a_spool_that_cannot_be_written_is_a_warning_not_a_failure() {
    let h = carry_home("documentation");
    std::fs::write(h.spool(), b"not a directory").unwrap();
    let env = common::port_env(&h);
    let tasks = vec!["t1".to_string(), "t2".to_string()];
    let doc = carry::carry_over(&env, "w1", &tasks, CARRY_WHY, "Moved").unwrap();
    assert_eq!(doc["ok"], json!(true), "{doc}");
    assert_eq!(doc["unrecorded_deletions"], json!(["t1", "t2"]));
    assert!(doc["warnings"][0]
        .as_str()
        .unwrap()
        .starts_with("task.deleted could not be recorded for 2 moved task(s) (t1, t2);"));
}
