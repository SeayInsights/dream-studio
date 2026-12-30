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
        task_of("t12", "w1", "pending", Some("twelfth"), Some("it works")),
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
        carry_step(14, "w1", &["t12"], "Half", CARRY_WHY),
        sql_step("DROP TRIGGER refuse_new", vec![]),
        // with no artifact table the split cannot be recorded
        sql_step("DROP TABLE business_work_order_artifacts", vec![]),
        carry_step(12, "w1", &["t6"], "No table", CARRY_WHY),
        carry_step(13, "w1", &[], "Empty", CARRY_WHY),
    ]);
    check("operator_carry_over", &scenario, door);
}

/// A carry record written by hand on a work order (`content` is the stored text, as is).
fn carry_record(wo: &str, content: &str) -> Value {
    sql_step(
        "INSERT INTO business_work_order_artifacts (work_order_id, kind, instance_key, content, \
         created_at, updated_at) VALUES (?, 'report', 'carry_over', ?, ?, ?)",
        vec![
            json!(wo),
            json!(content),
            json!("2029-12-03T00:00:00+00:00"),
            json!("2029-12-03T00:00:00+00:00"),
        ],
    )
}

/// Records that predate each entry naming its own destination or reason, and records that are
/// not records: what a carry makes of them, and what it refuses because of them.
#[test]
fn a_carry_reads_the_records_written_before_each_entry_named_its_destination() {
    let old = r#"{"reason": "old reason that is long enough", "carried_to": "w-old-dest",
        "carried_from": "w1", "moved": [{"from_task_id": "t0", "to_task_id": "x0",
        "title": "Old"}, "not a dict", {"to_task_id": "no source"}, {"from_task_id": ""}],
        "recorded_at": "2029-12-03T00:00:00+00:00"}"#;
    let nameless = r#"{"reason": "r", "carried_to": "", "carried_from": "w2",
        "moved": [{"from_task_id": "u0", "to_task_id": "y0", "title": "U"}]}"#;
    let scenario = seeded(vec![
        work_order("w1", "in_progress"),
        work_order("w2", "in_progress"),
        work_order("w3", "in_progress"),
        work_order("w4", "in_progress"),
        work_order("w5", "in_progress"),
        sql_step(
            "UPDATE business_work_orders SET work_order_type = 'documentation'",
            vec![],
        ),
        task_of("t0", "w1", "deleted", Some("carried before"), None),
        task_of("t1", "w1", "pending", Some("one"), Some("it works")),
        task_of("t2", "w1", "pending", Some("two"), Some("it works")),
        task_of("t3", "w1", "pending", Some("three"), Some("it works")),
        carry_record("w1", old),
        task_of(
            "u0",
            "w2",
            "pending",
            Some("carried, not yet projected"),
            None,
        ),
        task_of("u1", "w2", "pending", Some("one"), Some("it works")),
        task_of("u2", "w2", "pending", Some("two"), Some("it works")),
        carry_record("w2", nameless),
        task_of("v1", "w3", "pending", Some("one"), Some("it works")),
        task_of("v2", "w3", "pending", Some("two"), Some("it works")),
        carry_record("w3", "this is not json"),
        task_of("x1", "w4", "pending", Some("one"), Some("it works")),
        task_of("x2", "w4", "pending", Some("two"), Some("it works")),
        carry_record("w4", "[1, 2, 3]"),
        task_of("y1", "w5", "blocked", Some("one"), Some("it works")),
        task_of("y2", "w5", "pending", Some("two"), Some("it works")),
        // named only by an old-format record: refused, with the record's own destination
        carry_step(1, "w1", &["t0"], "Again", CARRY_WHY),
        carry_step(2, "w1", &["t1", "t0"], "Again", CARRY_WHY),
        // a record with no destination at all
        carry_step(3, "w2", &["u0"], "Again", CARRY_WHY),
        // the old entry is kept, with the destination and reason it was written under
        carry_step(4, "w1", &["t1"], "New", CARRY_WHY),
        carry_step(
            5,
            "w1",
            &["t2"],
            "Newer",
            "a different reason, also long enough",
        ),
        carry_step(6, "w2", &["u1"], "New", CARRY_WHY),
        // a record that is not JSON, or not an object, is no record
        carry_step(7, "w3", &["v1"], "New", CARRY_WHY),
        carry_step(8, "w4", &["x1"], "New", CARRY_WHY),
        // a blocked task is not open work that was completed
        carry_step(9, "w5", &["y1"], "New", CARRY_WHY),
        carry_step(10, "w5", &["y1", "y2", "zz"], "New", CARRY_WHY),
    ]);
    check("operator_carry_over_records", &scenario, door);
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

/// A carry record as `carry_over` writes it: `moved` entries are (from, to, destination).
fn record_json(from_wo: &str, carried_to: &str, moved: &[(&str, &str, &str)]) -> String {
    json!({
        "reason": "an earlier carry, long enough to weigh",
        "carried_to": carried_to,
        "carried_from": from_wo,
        "moved": moved.iter().map(|(from, to, dest)| json!({
            "from_task_id": from, "to_task_id": to, "title": format!("Task {from}"),
            "carried_to": dest, "reason": "an earlier carry, long enough to weigh",
        })).collect::<Vec<_>>(),
        "recorded_at": "2029-12-03T00:00:00+00:00",
    })
    .to_string()
}

/// A repeated carry is told what `carry-repair` will really do with each task it names: finish it,
/// finish it with `--include-unrecorded`, nothing it can do for an open row whose copy is gone (finish
/// the work, `task-done`), nothing for a deleted row whose copy is gone, and nothing at all for a
/// carry that is finished, including one that went on to a third work order.
#[test]
fn a_repeated_carry_is_told_what_carry_repair_will_do_with_each_task() {
    let scenario = seeded(vec![
        work_order("w1", "in_progress"),
        work_order("wd", "in_progress"),
        work_order("wa", "in_progress"),
        work_order("wm", "in_progress"),
        work_order("we", "in_progress"),
        sql_step(
            "UPDATE business_work_orders SET work_order_type = 'documentation'",
            vec![],
        ),
        task_of("a1", "w1", "pending", Some("one"), Some("it works")),
        task_of("a2", "w1", "pending", Some("two"), Some("it works")),
        task_of("a3", "w1", "in_progress", Some("three"), Some("it works")),
        task_of("a4", "w1", "deleted", Some("four"), Some("it works")),
        task_of("a5", "w1", "deleted", Some("five"), Some("it works")),
        task_of("a6", "w1", "deleted", Some("six"), Some("it works")),
        task_of("a7", "w1", "pending", Some("kept"), Some("it works")),
        // the copies that are there: e1 and e2 open, e6 open; e3, e4, e5 are not
        task_of("e1", "wd", "pending", Some("one"), Some("it works")),
        task_of("e2", "wd", "pending", Some("two"), Some("it works")),
        task_of("e6", "wd", "pending", Some("six"), Some("it works")),
        carry_record(
            "w1",
            &record_json(
                "w1",
                "wd",
                &[
                    ("a1", "e1", "wd"),
                    ("a3", "e3", "wd"),
                    ("a4", "e4", "wd"),
                    ("a5", "e5", "wd"),
                    ("a6", "e6", "wd"),
                ],
            ),
        ),
        // a2 is named by the destination's record alone; a5's copy was never linked back
        carry_record(
            "wd",
            &record_json(
                "w1",
                "wd",
                &[
                    ("a1", "e1", "wd"),
                    ("a2", "e2", "wd"),
                    ("a3", "e3", "wd"),
                    ("a4", "e4", "wd"),
                    ("a6", "e6", "wd"),
                ],
            ),
        ),
        // a chain: x1 went wa -> wm, and its copy y1 went on wm -> we as z1
        task_of("x1", "wa", "deleted", Some("chain"), Some("it works")),
        task_of("x2", "wa", "pending", Some("stays"), Some("it works")),
        task_of("y1", "wm", "deleted", Some("chain"), Some("it works")),
        task_of("z1", "we", "pending", Some("chain"), Some("it works")),
        carry_record("wa", &record_json("wa", "wm", &[("x1", "y1", "wm")])),
        carry_record(
            "wm",
            &record_json("wm", "we", &[("x1", "y1", "wm"), ("y1", "z1", "we")]),
        ),
        carry_record("we", &record_json("wm", "we", &[("y1", "z1", "we")])),
        carry_step(1, "w1", &["a1"], "Again", CARRY_WHY),
        carry_step(2, "w1", &["a2"], "Again", CARRY_WHY),
        carry_step(3, "w1", &["a3"], "Again", CARRY_WHY),
        carry_step(4, "w1", &["a4"], "Again", CARRY_WHY),
        carry_step(5, "w1", &["a5"], "Again", CARRY_WHY),
        carry_step(6, "w1", &["a6"], "Again", CARRY_WHY),
        carry_step(7, "w1", &["a1", "a2", "a3", "a5", "a7"], "Again", CARRY_WHY),
        carry_step(8, "wa", &["x1"], "Again", CARRY_WHY),
        carry_step(9, "wm", &["y1"], "Again", CARRY_WHY),
    ]);
    check("operator_carry_over_unfinished", &scenario, door);
}

/// A carry that was killed after it copied a task and before it recorded anything leaves the copy
/// on a work order of its own; the retry adopts it (and its work order) instead of making a third.
#[test]
fn a_retry_adopts_the_copies_an_interrupted_carry_made() {
    let carried = |on: &str| {
        format!(
            "Carried out of work order w5 on 2029-12-02 because the scope changed.\n\nReason given: \
             {CARRY_WHY}\n\nThese tasks were authored on 'x' and turned out to belong to \
             different work. ({on})"
        )
    };
    let scenario = seeded(vec![
        work_order("w5", "in_progress"),
        work_order("wo1", "in_progress"),
        work_order("wo2", "in_progress"),
        work_order("wo3", "in_progress"),
        sql_step(
            "UPDATE business_work_orders SET work_order_type = 'documentation'",
            vec![],
        ),
        sql_step(
            "UPDATE business_work_orders SET description = ? WHERE work_order_id = 'wo1'",
            vec![json!(carried("wo1"))],
        ),
        sql_step(
            "UPDATE business_work_orders SET description = ? WHERE work_order_id = 'wo2'",
            vec![json!(carried("wo2"))],
        ),
        // a work order carried out of a different one is not a candidate
        sql_step(
            "UPDATE business_work_orders SET description = ? WHERE work_order_id = 'wo3'",
            vec![json!(carried("wo3").replace("w5", "w9"))],
        ),
        task_of("o1", "w5", "pending", Some("one"), Some("it works")),
        task_of("o2", "w5", "pending", Some("two"), Some("it works")),
        task_of("o3", "w5", "pending", Some("three"), Some("it works")),
        task_of("o4", "w5", "pending", Some("four"), Some("it works")),
        task_of("o5", "w5", "pending", Some("kept"), Some("it works")),
        // copies made by a carry that died: same title, description and criterion
        task_of("c1", "wo1", "pending", Some("one"), Some("it works")),
        task_of("c2", "wo1", "pending", Some("two"), Some("it works")),
        task_of("c3", "wo2", "pending", Some("three"), Some("it works")),
        // the copy of o4 sits on a work order that is not an interrupted carry's
        task_of("c4", "wo3", "pending", Some("four"), Some("it works")),
        sql_step(
            "UPDATE business_tasks SET title = 'Task o1 \u{e9}', description = 'one' \
             WHERE task_id = 'c1'",
            vec![],
        ),
        sql_step(
            "UPDATE business_tasks SET title = 'Task o2 \u{e9}', description = 'two' \
             WHERE task_id = 'c2'",
            vec![],
        ),
        sql_step(
            "UPDATE business_tasks SET title = 'Task o3 \u{e9}', description = 'three' \
             WHERE task_id = 'c3'",
            vec![],
        ),
        sql_step(
            "UPDATE business_tasks SET title = 'Task o4 \u{e9}', description = 'four' \
             WHERE task_id = 'c4'",
            vec![],
        ),
        carry_step(1, "w5", &["o1", "o2", "o3"], "Retried", CARRY_WHY),
        // o4's copy is not on an interrupted carry's work order: a new copy is made
        carry_step(2, "w5", &["o4"], "Plain", CARRY_WHY),
    ]);
    check("operator_carry_over_adoption", &scenario, door);
}

/// The sentences a carry that stopped part way, or could not record itself, ends in, against
/// `_partial_advice` and `_record_failure_advice`. Neither can be reached through a home alone (Python's
/// `create_task` does not fail on a locked or odd database, it swallows), so the text is compared
/// directly, for every branch and for `repr` of what the failed move answered.
#[test]
fn the_advice_after_a_carry_stopped_is_pythons_text() {
    let made = [
        json!({"ok": false, "error": "OperationalError: database is locked"}),
        json!({"ok": false, "error": "it's \"odd\" \u{e9} \u{1F600}\n", "n": null, "l": [1, "a", true, {"k": false}]}),
    ];
    let mut cases: Vec<Value> = Vec::new();
    for m in &made {
        for moved in [vec![], vec!["t1"], vec!["t1", "t2"]] {
            cases.push(
                json!({"fn": "partial", "wo": "w1", "new": "n1", "task": "t9",
                "made": m, "moved": moved, "unmoved": ["t9", "t10"]}),
            );
        }
    }
    let causes = [
        Value::Null,
        json!("the write returned False"),
        json!("OperationalError: database is locked"),
    ];
    for source in &causes {
        for destination in &causes {
            if source.is_null() && destination.is_null() {
                continue; // both landed: there is no advice to give
            }
            for unmoved in [vec![], vec!["t2"], vec!["t2", "t3"]] {
                cases.push(
                    json!({"fn": "failure", "wo": "w1", "new": "n1", "task": "t1",
                    "source": source, "destination": destination, "unmoved": unmoved}),
                );
            }
        }
    }
    let inputs = json!({"cases": cases});
    let want = ds_golden::golden(
        env!("CARGO_MANIFEST_DIR"),
        "operator_carry_advice",
        &inputs,
        |py| {
            let printed = py.run(
            "import json, sys\n\
             from core.work_orders.carry_over import _partial_advice, _record_failure_advice\n\
             out = []\n\
             for c in json.loads(sys.argv[1]):\n\
             \x20   if c['fn'] == 'partial':\n\
             \x20       moved = [{'from_task_id': t} for t in c['moved']]\n\
             \x20       out.append(_partial_advice(c['wo'], c['new'], c['task'], c['made'], moved, c['unmoved']))\n\
             \x20   else:\n\
             \x20       out.append(_record_failure_advice(c['wo'], c['new'], c['task'], source_cause=c['source'], destination_cause=c['destination'], unmoved=c['unmoved']))\n\
             print(json.dumps(out))\n",
            &[&inputs["cases"].to_string()],
        );
            serde_json::from_str(&printed).unwrap()
        },
    );
    let got: Vec<Value> = cases
        .iter()
        .map(|c| {
            let strings = |k: &str| -> Vec<String> {
                c[k].as_array()
                    .unwrap()
                    .iter()
                    .map(|v| v.as_str().unwrap().to_string())
                    .collect()
            };
            let text = if c["fn"] == "partial" {
                let moved: Vec<Value> = strings("moved")
                    .into_iter()
                    .map(|t| json!({"from_task_id": t}))
                    .collect();
                carry::partial_advice(
                    "w1",
                    "n1",
                    "t9",
                    &carry::py_repr(&c["made"]),
                    &moved,
                    &strings("unmoved"),
                )
            } else {
                carry::record_failure_advice(
                    "w1",
                    "n1",
                    "t1",
                    c["source"].as_str(),
                    c["destination"].as_str(),
                    &strings("unmoved"),
                )
            };
            json!(text)
        })
        .collect();
    assert_eq!(json!(got), want);
}

/// The real clock: the projection reads only the events after its cursor, so a clock pinned to
/// one instant would leave a `task.deleted` unapplied, which these tests look at.
fn live_env(h: &common::Home) -> Env {
    common::port_env(h);
    Env::live(h.db(), h.spool())
}

fn locked_out() -> DoorError {
    DoorError::Sqlite(rusqlite::Error::SqliteFailure(
        rusqlite::ffi::Error::new(rusqlite::ffi::SQLITE_BUSY),
        Some("database is locked".into()),
    ))
}

/// The record of a work order's carry, parsed.
fn carry_record_of(h: &common::Home, wo: &str) -> Option<Value> {
    rusqlite::Connection::open(h.db())
        .unwrap()
        .query_row(
            "SELECT content FROM business_work_order_artifacts WHERE work_order_id = ? \
             AND kind = 'report' AND instance_key = 'carry_over'",
            [wo],
            |r| r.get::<_, String>(0),
        )
        .ok()
        .map(|c| serde_json::from_str(&c).unwrap())
}

fn status_of(h: &common::Home, task: &str, wo: &str) -> Option<String> {
    rusqlite::Connection::open(h.db())
        .unwrap()
        .query_row(
            "SELECT status FROM business_tasks WHERE task_id = ? AND work_order_id = ?",
            [task, wo],
            |r| r.get(0),
        )
        .ok()
}

/// A carry whose second move fails leaves the first moved and recorded on BOTH work orders, so the
/// original's close gate exempts it, and says what moved and what did not. (The Python
/// `test_a_carry_that_fails_halfway_records_what_it_moved`, with the move replaced the same way.)
#[test]
fn a_carry_that_fails_on_its_second_task_records_the_first() {
    for failure in [
        locked_out as fn() -> DoorError,
        // a move that answers "no" rather than raising
        || DoorError::Runtime("unused".into()),
    ] {
        let raised = matches!(failure(), DoorError::Sqlite(_));
        let h = carry_home("documentation");
        let env = live_env(&h);
        let calls = std::cell::Cell::new(0);
        let tasks = vec!["t1".to_string(), "t2".to_string()];
        let doc = carry::carry_over_using(
            &env,
            "w1",
            &tasks,
            CARRY_WHY,
            "Moved",
            std::time::Duration::from_secs(1),
            &|env, t| {
                calls.set(calls.get() + 1);
                if calls.get() == 2 {
                    return if raised {
                        Err(failure())
                    } else {
                        Ok(json!({"ok": false, "error": "refused"}))
                    };
                }
                ds_doors::create::create_task(env, t)
            },
        )
        .unwrap();
        assert_eq!(doc["ok"], json!(false), "{doc}");
        let new_wo = doc["partial_work_order"].as_str().unwrap().to_string();
        assert_eq!(doc["unmoved"], json!(["t2"]));
        let moved = doc["moved"].as_array().unwrap().clone();
        assert_eq!(moved.len(), 1, "{doc}");
        assert_eq!(moved[0]["from_task_id"], json!("t1"));
        assert_eq!(moved[0]["carried_to"], json!(new_wo));
        let made = if raised {
            "{'ok': False, 'error': 'OperationalError: database is locked'}"
        } else {
            "{'ok': False, 'error': 'refused'}"
        };
        assert_eq!(
            doc["error"].as_str().unwrap(),
            carry::partial_advice("w1", &new_wo, "t2", made, &moved, &["t2".to_string()]),
        );
        // the first task is gone from the original and recorded on both sides; the second is
        // still there, open
        assert_eq!(status_of(&h, "t1", "w1").as_deref(), Some("deleted"));
        assert_eq!(status_of(&h, "t2", "w1").as_deref(), Some("pending"));
        for wo in ["w1", new_wo.as_str()] {
            let record = carry_record_of(&h, wo).expect("a record on both work orders");
            assert_eq!(record["moved"].as_array().unwrap().len(), 1, "{record}");
            assert_eq!(record["moved"][0]["from_task_id"], json!("t1"));
            assert_eq!(record["carried_from"], json!("w1"));
        }
        // naming the moved one again is refused with where it went, not as "completed"
        let again = carry::carry_over(&env, "w1", &["t1".to_string()], CARRY_WHY, "Again").unwrap();
        assert_eq!(again["ok"], json!(false));
        assert_eq!(again["already_carried"], json!({"t1": new_wo}));
        // nothing has moved when the FIRST move fails
        let h = carry_home("documentation");
        let env = live_env(&h);
        let doc = carry::carry_over_using(
            &env,
            "w1",
            &tasks,
            CARRY_WHY,
            "Moved",
            std::time::Duration::from_secs(1),
            &|_, _| Ok(json!({"ok": false, "error": "refused"})),
        )
        .unwrap();
        assert_eq!(doc["moved"], json!([]));
        assert_eq!(doc["unmoved"], json!(["t1", "t2"]));
        assert!(doc["error"].as_str().unwrap().contains("Nothing was moved"));
        let new_wo = doc["partial_work_order"].as_str().unwrap();
        assert!(carry_record_of(&h, "w1").is_none());
        assert!(carry_record_of(&h, new_wo).is_none());
        assert_eq!(status_of(&h, "t1", "w1").as_deref(), Some("pending"));
    }
}

fn lock_path(h: &common::Home) -> std::path::PathBuf {
    let mut name = h.db().file_name().unwrap().to_os_string();
    name.push(".carry.lock");
    h.db().with_file_name(name)
}

/// A carry waits for the carry lock for a while and is then refused without having written
/// anything; once the holder lets go, the same carry goes through.
#[test]
fn a_carry_is_refused_while_another_holds_the_carry_lock_and_writes_nothing() {
    let h = carry_home("documentation");
    let env = common::port_env(&h);
    let holder = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(lock_path(&h))
        .unwrap();
    holder.lock().unwrap();
    let tasks = vec!["t1".to_string()];
    let started = std::time::Instant::now();
    let doc = carry::carry_over_waiting(
        &env,
        "w1",
        &tasks,
        CARRY_WHY,
        "Moved",
        std::time::Duration::from_millis(300),
    )
    .unwrap();
    assert!(started.elapsed() >= std::time::Duration::from_millis(300));
    assert_eq!(doc["ok"], json!(false), "{doc}");
    let error = doc["error"].as_str().unwrap();
    assert!(
        error.starts_with("another carry-over is in progress: ")
            && error.ends_with(".carry.lock is held by another process that is still running"),
        "{error}"
    );
    assert_eq!(count(&h, "business_work_orders"), 1, "nothing was written");
    assert_eq!(count(&h, "business_tasks"), 3);

    holder.unlock().unwrap();
    let doc = carry::carry_over_waiting(
        &env,
        "w1",
        &tasks,
        CARRY_WHY,
        "Moved",
        std::time::Duration::from_millis(300),
    )
    .unwrap();
    assert_eq!(doc["ok"], json!(true), "{doc}");
}

/// Two carries of one task cannot both succeed: the second would read "not carried yet" while the
/// first is still creating the work order and its tasks. The first is held inside its move until
/// the second has arrived; with the lock the second waits and is then refused as already carried,
/// without it both are accepted. (The Python
/// `test_two_concurrent_carries_of_the_same_task_cannot_both_succeed`.)
#[test]
fn two_concurrent_carries_of_one_task_cannot_both_succeed() {
    let h = carry_home("documentation");
    common::port_env(&h);
    let (db, spool) = (h.db(), h.spool());
    let (inside_tx, inside_rx) = std::sync::mpsc::channel::<()>();
    let tasks = vec!["t1".to_string()];

    let first = {
        let (db, spool, tasks) = (db.clone(), spool.clone(), tasks.clone());
        std::thread::spawn(move || {
            let env = Env::live(db, spool);
            carry::carry_over_using(
                &env,
                "w1",
                &tasks,
                CARRY_WHY,
                "First",
                std::time::Duration::from_secs(30),
                &|env, t| {
                    inside_tx.send(()).unwrap();
                    // long enough for the other carry to have read the record, if it can
                    std::thread::sleep(std::time::Duration::from_millis(1500));
                    ds_doors::create::create_task(env, t)
                },
            )
            .unwrap()
        })
    };
    inside_rx.recv().unwrap();
    let second = {
        let (db, spool, tasks) = (db.clone(), spool.clone(), tasks.clone());
        std::thread::spawn(move || {
            let env = Env::live(db, spool);
            carry::carry_over_waiting(
                &env,
                "w1",
                &tasks,
                CARRY_WHY,
                "Second",
                std::time::Duration::from_secs(30),
            )
            .unwrap()
        })
    };
    let (first, second) = (first.join().unwrap(), second.join().unwrap());
    let ok = [&first, &second]
        .iter()
        .filter(|d| d["ok"] == json!(true))
        .count();
    assert_eq!(ok, 1, "exactly one carry succeeds: {first} / {second}");
    assert_eq!(first["ok"], json!(true), "{first}");
    assert_eq!(second["already_carried"]["t1"], first["carried_to"]);
    assert_eq!(count(&h, "business_work_orders"), 2, "one new work order");
    assert_eq!(count(&h, "business_tasks"), 4, "one copy of the task");
}
