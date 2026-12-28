//! Parity between the Python `ds work-order` doors and this crate: `task-start`, `task-done`
//! and `start`.
//!
//! Each scenario seeds a fresh home, runs doors on a pinned clock with pinned ids, and after
//! each door compares the printed documents, the exit code, stderr, the rows of the tables the
//! door touches and the spool, with what the Python code did (recorded once in `tests/golden/`
//! by `rust/tools/regen-golden.sh`; see `ds-golden`). No Python runs in a normal `cargo test`.

mod common;

use common::{check, DoorRun, Home};
use ds_doors::create::{self, AddTask, NewWorkOrder};
use ds_doors::{start, tasks, DoorError, Env};
use serde_json::{json, Value};

fn door(env: &Env, h: &Home, step: &Value) -> Result<DoorRun, DoorError> {
    let wo = step["wo"].as_str().unwrap_or("");
    let task = step["task"].as_str().unwrap_or("");
    let src = h.root.join("src");
    match step["name"].as_str().unwrap() {
        "task-start" => {
            let doc = tasks::start_task(env, wo, task, None)?;
            let code = if ds_doors::is_ok(&doc) { 0 } else { 1 };
            Ok((vec![doc], vec![], code))
        }
        "task-done" => {
            let doc = tasks::mark_task_done(env, wo, task, None)?;
            let code = if ds_doors::is_ok(&doc) { 0 } else { 1 };
            Ok((tasks::task_done_documents(doc, wo, &src), vec![], code))
        }
        "start" => {
            let cwd = h.root.join(step["cwd"].as_str().unwrap_or("src"));
            let opts = start::Options {
                source_root: &src,
                cwd: &cwd,
                in_sequence: step["in_sequence"].as_bool().unwrap_or(false),
                accept_structure: step["accept_structure"].as_str(),
                checkout: None,
                actor: None,
            };
            let (doc, notes) = start::start_work_order(env, wo, &opts)?;
            let code = if ds_doors::is_ok(&doc) { 0 } else { 1 };
            Ok((vec![doc], notes.stderr, code))
        }
        "create" => {
            let s = |k: &str| step[k].as_str();
            let w = NewWorkOrder {
                project_id: s("project").unwrap(),
                milestone_id: s("milestone"),
                title: s("title").unwrap(),
                description: s("description").unwrap_or(""),
                work_order_type: s("type"),
                priority: s("priority").unwrap_or("normal"),
                originating_symptom: s("symptom"),
                module_boundary: s("boundary"),
                actor: None,
            };
            let (docs, code) = create::create_command(env, &w)?;
            Ok((printed(docs), vec![], code))
        }
        "add-task" => {
            let s = |k: &str| step[k].as_str();
            let a = AddTask {
                work_order_id: wo,
                title: s("title").unwrap(),
                description: s("description").unwrap_or(""),
                acceptance_criteria: s("acceptance"),
                why: s("why"),
                project_id: s("project"),
                source_root: &src,
                actor: None,
            };
            let (docs, code) = create::add_task_command(env, &a)?;
            Ok((printed(docs), vec![], code))
        }
        other => panic!("unknown door {other}"),
    }
}

/// What a command printed as the reference records it: each JSON document, and each non-blank
/// line of text on its own, trimmed.
fn printed(blocks: Vec<Value>) -> Vec<Value> {
    blocks
        .into_iter()
        .flat_map(|b| match b {
            Value::String(text) => text
                .lines()
                .map(str::trim)
                .filter(|l| !l.is_empty())
                .map(|l| json!(l))
                .collect::<Vec<_>>(),
            doc => vec![doc],
        })
        .collect()
}

fn sql(sql: &str, params: Vec<Value>) -> Value {
    json!({"kind": "sql", "sql": sql, "params": params})
}

fn at(n: u32) -> String {
    format!("2030-01-01T00:{:02}:{:02}+00:00", n / 60, n % 60)
}

fn door_step(name: &str, n: u32, wo: &str, task: &str) -> Value {
    json!({"kind": "door", "name": name, "at": at(n), "wo": wo, "task": task})
}

fn project(id: &str, path: Option<&str>) -> Value {
    sql(
        "INSERT INTO business_projects (project_id, name, description, status, created_at, \
         updated_at, project_path) VALUES (?, ?, ?, 'active', ?, ?, ?)",
        vec![
            json!(id),
            json!(format!("Project {id}")),
            json!("What the project is for"),
            json!("2029-12-01T00:00:00+00:00"),
            json!("2029-12-01T00:00:00+00:00"),
            path.map(|p| json!(p)).unwrap_or(Value::Null),
        ],
    )
}

fn milestone(id: &str, project: &str, order: i64) -> Value {
    sql(
        "INSERT INTO business_milestones (milestone_id, project_id, title, description, status, \
         created_at, updated_at, order_index) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)",
        vec![
            json!(id),
            json!(project),
            json!(format!("Milestone {id}")),
            json!("What the milestone delivers"),
            json!("2029-12-01T00:00:00+00:00"),
            json!("2029-12-01T00:00:00+00:00"),
            json!(order),
        ],
    )
}

#[allow(clippy::too_many_arguments)]
fn work_order(
    id: &str,
    project: &str,
    milestone: &str,
    status: &str,
    ty: &str,
    description: &str,
    sequence: Option<i64>,
) -> Value {
    sql(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, \
         status, created_at, description, work_order_type, updated_at, sequence_order, \
         last_updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        vec![
            json!(id),
            json!(project),
            json!(milestone),
            json!(format!("Work order {id}")),
            json!(status),
            json!("2029-12-02T00:00:00+00:00"),
            json!(description),
            json!(ty),
            json!("2029-12-02T00:00:00+00:00"),
            sequence.map(|s| json!(s)).unwrap_or(Value::Null),
            json!("2029-12-02 00:00:00"),
        ],
    )
}

fn task(id: &str, wo: &str, project: &str, n: u32, status: &str, criteria: Option<&str>) -> Value {
    sql(
        "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description, \
         status, created_at, updated_at, acceptance_criteria) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        vec![
            json!(id),
            json!(wo),
            json!(project),
            json!(format!("Task {id}")),
            json!("a task"),
            json!(status),
            json!(format!("2029-12-03T00:00:{n:02}+00:00")),
            json!(format!("2029-12-03T00:00:{n:02}+00:00")),
            criteria.map(|c| json!(c)).unwrap_or(Value::Null),
        ],
    )
}

/// The `work_order.created` event that marks a work order as authored by the authority.
fn created_event(wo: &str, project: &str, milestone: &str) -> Value {
    sql(
        "INSERT INTO business_canonical_events (event_id, event_type, event_timestamp, trace, \
         payload, work_order_id, project_id, milestone_id) VALUES (?, 'work_order.created', ?, \
         ?, '{}', ?, ?, ?)",
        vec![
            json!(format!("created-{wo}")),
            json!("2029-12-02T00:00:00+00:00"),
            json!(json!({"domain": "sdlc", "work_order_id": wo}).to_string()),
            json!(wo),
            json!(project),
            json!(milestone),
        ],
    )
}

fn git(cwd: &str, args: &[&str]) -> Value {
    json!({"kind": "git", "cwd": cwd, "args": args})
}

fn write(path: &str, text: &str) -> Value {
    json!({"kind": "write", "path": path, "text": text})
}

const LONG: &str = "A work order that is described at some length so that it reads like one.";

#[test]
fn task_start_and_done_without_a_repository() {
    let scenario = json!({"steps": [
        project("p1", None),
        milestone("m1", "p1", 1),
        work_order("w1", "p1", "m1", "in_progress", "infrastructure", LONG, None),
        work_order("w2", "p1", "m1", "in_progress", "infrastructure", LONG, None),
        task("t1", "w1", "p1", 1, "pending", Some("TEST-CHECK: tests/a.py")),
        task("t2", "w1", "p1", 2, "pending", None),
        task("t3", "w1", "p1", 3, "pending", None),
        task("u1", "w2", "p1", 4, "pending", None),
        door_step("task-start", 1, "w1", "t1"),
        door_step("task-start", 2, "w1", "t1"),
        door_step("task-start", 3, "w1", "t2"),
        door_step("task-start", 4, "w1", "nope"),
        door_step("task-start", 5, "w1", "u1"),
        door_step("task-done", 6, "w1", "t1"),
        door_step("task-start", 7, "w1", "t1"),
        door_step("task-done", 8, "w1", "t1"),
        door_step("task-done", 9, "w1", "u1"),
        door_step("task-done", 10, "w1", "ghost"),
        door_step("task-done", 11, "w1", "t3"),
        door_step("task-done", 12, "w1", "t2"),
    ]});
    check("tasks_without_repository", &scenario, door);
}

fn dependency(wo: &str, on: &str) -> Value {
    sql(
        "INSERT INTO work_order_dependencies (work_order_id, depends_on_id, created_at) \
         VALUES (?, ?, '2029-12-02T00:00:00+00:00')",
        vec![json!(wo), json!(on)],
    )
}

fn start_step(n: u32, wo: &str) -> Value {
    door_step("start", n, wo, "")
}

#[test]
fn start_in_a_project_with_no_repository() {
    let multi = "TEST-CHECK: tests/b.py\nthe second line of the criteria\n  and an indented third";
    let mut in_seq = start_step(10, "w5");
    in_seq["in_sequence"] = json!(true);
    let scenario = json!({"steps": [
        project("p1", None),
        milestone("m1", "p1", 1),
        milestone("m2", "p1", 2),
        work_order("w1", "p1", "m1", "created", "infrastructure", LONG, Some(1)),
        work_order("w2", "p1", "m1", "created", "api_endpoint", LONG, Some(2)),
        work_order("w3", "p1", "m1", "closed", "infrastructure", LONG, None),
        work_order("w4", "p1", "m2", "created", "infrastructure", LONG, None),
        work_order("w5", "p1", "m1", "created", "infrastructure", LONG, Some(5)),
        work_order("w6", "p1", "m1", "created", "documentation", "short", None),
        work_order("w8", "p1", "m1", "cancelled", "infrastructure", LONG, None),
        work_order("w9", "p1", "m1", "closed", "infrastructure", LONG, None),
        work_order("w10", "p1", "m1", "created", "infrastructure", LONG, None),
        dependency("w2", "w1"),
        dependency("w10", "w9"),
        task("t1", "w1", "p1", 1, "pending", Some(multi)),
        task("t2", "w1", "p1", 2, "pending", None),
        task("t3", "w1", "p1", 3, "complete", Some("TEST-CHECK: tests/c.py")),
        task("t4", "w2", "p1", 4, "pending", Some("TEST-CHECK: tests/d.py")),
        task("t5", "w4", "p1", 5, "pending", None),
        start_step(1, "nope"),
        start_step(2, "w3"),
        start_step(3, "w8"),
        start_step(4, "w2"),
        start_step(5, "w1"),
        start_step(6, "w1"),
        start_step(7, "w2"),
        start_step(8, "w4"),
        start_step(9, "w6"),
        start_step(11, "w10"),
        in_seq,
    ]});
    check("start_without_repository", &scenario, door);
}

#[test]
fn start_warns_and_records_structure_exceptions() {
    let mut short = start_step(5, "s2");
    short["accept_structure"] = json!("too short");
    let mut valid = start_step(6, "s2");
    valid["accept_structure"] = json!("  a one-task work order on purpose, see the plan  ");
    let mut again = start_step(7, "s2");
    again["accept_structure"] = json!("a one-task work order on purpose, see the plan");
    let scenario = json!({"steps": [
        project("p1", None),
        milestone("m1", "p1", 1),
        work_order("s1", "p1", "m1", "created", "infrastructure", LONG, Some(1)),
        work_order("s2", "p1", "m1", "created", "infrastructure", LONG, Some(2)),
        work_order("s3", "p1", "m1", "created", "ui_page", LONG, Some(3)),
        work_order("s4", "p1", "m1", "created", "saas_feature", LONG, Some(4)),
        created_event("s2", "p1", "m1"),
        created_event("s4", "p1", "m1"),
        task("a1", "s2", "p1", 1, "pending", Some("TEST-CHECK: tests/a.py")),
        task("a2", "s4", "p1", 2, "pending", Some("TEST-CHECK: tests/a.py")),
        task("a3", "s4", "p1", 3, "pending", Some("TEST-CHECK: tests/b.py")),
        task("a4", "s4", "p1", 4, "pending", Some("TEST-CHECK: tests/c.py")),
        start_step(1, "s4"),
        // s3 is a UI page with no locked brief: whether Python asks first depends on whether
        // stdin is a terminal, and Windows reports NUL as one, so it is not recorded here.
        start_step(3, "s2"),
        start_step(4, "s1"),
        short,
        valid,
        again,
    ]});
    check("start_structure_and_warnings", &scenario, door);
}

#[test]
fn start_refuses_what_it_does_not_port_before_writing() {
    let h = common::new_home();
    let env = common::port_env(&h);
    for sql in [
        "INSERT INTO business_projects (project_id, name, description, status, created_at, \
         updated_at) VALUES ('p1', 'P', 'd', 'active', 'x', 'x')",
        "INSERT INTO business_milestones (milestone_id, project_id, title, description, status, \
         created_at, updated_at, order_index) VALUES ('m1', 'p1', 't', 'd', 'pending', 'x', 'x', 1)",
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, status, \
         created_at, description, work_order_type, updated_at) VALUES ('w1', 'p1', 'm1', 't', \
         'created', 'x', 'a description that is long enough to pass the length floor ok', \
         'weird_type', 'x')",
    ] {
        rusqlite::Connection::open(h.db()).unwrap().execute(sql, []).unwrap();
    }
    let src = h.root.join("src");
    let opts = start::Options {
        source_root: &src,
        cwd: &src,
        in_sequence: false,
        accept_structure: None,
        checkout: None,
        actor: None,
    };
    let before = common::snapshot(&h);
    // A type no built-in declares: the pack manifests are not read, so it is refused.
    assert!(matches!(
        start::start_work_order(&env, "w1", &opts),
        Err(DoorError::Refused(_))
    ));
    // An explicit checkout is the bound start.
    let bound = start::Options {
        checkout: Some(&src),
        ..opts
    };
    assert!(matches!(
        start::start_work_order(&env, "w1", &bound),
        Err(DoorError::Refused(_))
    ));
    assert_eq!(common::snapshot(&h), before, "a refusal writes nothing");
}

fn git_scenario(project_path: Option<&str>) -> Value {
    json!({"steps": [
        git("src", &["init", "-q", "-b", "main"]),
        write("src/a.txt", "one\n"),
        git("src", &["add", "-A"]),
        git("src", &["commit", "-q", "-m", "base"]),
        project("p1", project_path),
        milestone("m1", "p1", 1),
        work_order("g1", "p1", "m1", "created", "infrastructure", LONG, Some(1)),
        work_order("g2", "p1", "m1", "created", "infrastructure", LONG, Some(2)),
        work_order("g3", "p1", "m1", "created", "infrastructure", LONG, Some(3)),
        task("gt4", "g3", "p1", 4, "pending", None),
        task("gt1", "g1", "p1", 1, "pending", Some("TEST-CHECK: tests/a.py")),
        task("gt2", "g1", "p1", 2, "pending", Some("TEST-CHECK: tests/b.py")),
        task("gt3", "g2", "p1", 3, "pending", None),
        start_step(1, "g1"),
        start_step(9, "g3"),
        door_step("task-start", 2, "g1", "gt1"),
        write("src/b.txt", "two\n"),
        git("src", &["add", "-A"]),
        git("src", &["commit", "-q", "-m", "work on gt1"]),
        door_step("task-done", 3, "g1", "gt1"),
        door_step("task-start", 4, "g1", "gt2"),
        write("src/c.txt", "three\n"),
        git("src", &["add", "-A"]),
        git("src", &["commit", "-q", "-m", "work on gt2"]),
        door_step("task-done", 5, "g1", "gt2"),
        door_step("task-done", 6, "g1", "gt2"),
        start_step(7, "g2"),
        door_step("task-done", 8, "g2", "gt3"),
        // g3 began before g1's commits, which g1 already owns: they are not g3's.
        door_step("task-done", 10, "g3", "gt4"),
    ]})
}

#[test]
fn a_work_order_in_a_git_repository_records_its_boundary() {
    check("git_boundary_and_ownership", &git_scenario(None), door);
}

#[test]
fn a_registered_project_also_records_which_commits_each_work_order_owns() {
    check(
        "git_commit_ownership",
        &git_scenario(Some("{ROOT}/src")),
        door,
    );
}

fn step_of(name: &str, n: u32, fields: Value) -> Value {
    let mut m = json!({"kind": "door", "name": name, "at": at(n)});
    for (k, v) in fields.as_object().unwrap() {
        m[k] = v.clone();
    }
    m
}

#[test]
fn create_work_order_refuses_and_creates_like_python() {
    let long = LONG;
    let claim = "There is no caller of the reconcile path anywhere, so it never runs. The \
                 description is long enough to be registered all the same.";
    let scenario = json!({"steps": [
        project("p1", None),
        milestone("m1", "p1", 1),
        step_of("create", 1, json!({"project": "p1", "title": "t", "description": long})),
        step_of("create", 2, json!({"project": "p1", "milestone": "m1", "title": "t",
            "description": long, "priority": "urgent"})),
        step_of("create", 3, json!({"project": "p1", "milestone": "m1", "title": "t",
            "description": "too short"})),
        step_of("create", 4, json!({"project": "nope", "milestone": "m1", "title": "t",
            "description": long})),
        step_of("create", 5, json!({"project": "p1", "milestone": "nope", "title": "t",
            "description": long})),
        step_of("create", 6, json!({"project": "p1", "milestone": "m1", "title": "First",
            "description": long, "type": "infrastructure", "priority": "defect",
            "boundary": "core/gates, docs, tests, two words"})),
        step_of("create", 7, json!({"project": "p1", "milestone": "m1", "title": "Second",
            "description": claim, "symptom": "the symptom, as the operator saw it"})),
        step_of("create", 8, json!({"project": "p1", "milestone": "m1", "title": "Third",
            "description": format!("{long}\n\nModule boundary: a/b.py."),
            "boundary": "x/y"})),
        step_of("create", 9, json!({"project": "p1", "milestone": "m1", "title": "Fourth",
            "description": long, "boundary": "not a path, nor this one"})),
        step_of("create", 11, json!({"project": "p1", "milestone": "m1", "title": "59",
            "description": "x".repeat(59)})),
        step_of("create", 12, json!({"project": "p1", "milestone": "m1", "title": "60",
            "description": "x".repeat(60)})),
        step_of("create", 10, json!({"project": "p1", "milestone": "m1", "title": "Fifth",
            "description": format!("  {long}  "), "boundary": "src/one.rs"})),
    ]});
    check("create_work_order", &scenario, door);
}

#[test]
fn create_work_order_refuses_a_type_it_cannot_know() {
    let h = common::new_home();
    let env = common::port_env(&h);
    for sql in [
        "INSERT INTO business_projects (project_id, name, description, status, created_at, \
         updated_at) VALUES ('p1', 'P', 'd', 'active', 'x', 'x')",
        "INSERT INTO business_milestones (milestone_id, project_id, title, description, status, \
         created_at, updated_at, order_index) VALUES ('m1', 'p1', 't', 'd', 'pending', 'x', 'x', 1)",
    ] {
        rusqlite::Connection::open(h.db()).unwrap().execute(sql, []).unwrap();
    }
    let before = common::snapshot(&h);
    let w = NewWorkOrder {
        project_id: "p1",
        milestone_id: Some("m1"),
        title: "t",
        description: LONG,
        work_order_type: Some("a_pack_type"),
        priority: "normal",
        originating_symptom: None,
        module_boundary: None,
        actor: None,
    };
    assert!(matches!(
        create::create_work_order(&env, &w),
        Err(DoorError::Refused(_))
    ));
    assert_eq!(common::snapshot(&h), before, "a refusal writes nothing");
}

#[test]
fn add_task_admission_matches_python() {
    let bounded = format!("{LONG}\n\nModule boundary: core/, docs.");
    let scenario = json!({"steps": [
        write("src/tests/a.py", "def test_a():\n    pass\n"),
        write("src/core/x.py", "x = 1\n"),
        write("src/docs/readme.md", "# readme\n"),
        write("src/tests/core/y.py", "y = 1\n"),
        project("p1", None),
        milestone("m1", "p1", 1),
        work_order("a1", "p1", "m1", "created", "infrastructure", &bounded, None),
        work_order("a2", "p1", "m1", "created", "infrastructure", LONG, None),
        task("e1", "a1", "p1", 1, "pending", Some("TEST-CHECK: tests/a.py")),
        task("e2", "a1", "p1", 2, "complete", Some("SQL-CHECK: SELECT 1")),
        step_of("add-task", 1, json!({"wo": "a1", "title": "No criterion"})),
        step_of("add-task", 2, json!({"wo": "a1", "title": "Short reason", "why": "too short"})),
        step_of("add-task", 20, json!({"wo": "a2", "title": "Nineteen", "why": "a".repeat(19)})),
        step_of("add-task", 21, json!({"wo": "a2", "title": "Twenty", "why": "a".repeat(20)})),
        step_of("add-task", 3, json!({"wo": "a1", "title": "A declared reason",
            "why": "the claim is about a human reading the page, which no check can see"})),
        step_of("add-task", 4, json!({"wo": "a1", "title": "Runnable",
            "acceptance": "TEST-CHECK: tests/a.py::test_a"})),
        step_of("add-task", 5, json!({"wo": "a1", "title": "Missing file",
            "acceptance": "TEST-CHECK: tests/missing.py"})),
        step_of("add-task", 6, json!({"wo": "a1", "title": "  RUNNABLE ",
            "acceptance": "TEST-CHECK: tests/a.py"})),
        step_of("add-task", 7, json!({"wo": "a1", "title": "Same check, other words",
            "acceptance": "TEST-CHECK: tests/a.py"})),
        step_of("add-task", 8, json!({"wo": "a1", "title": "A command",
            "acceptance": "TEST-CHECK: cmd: cargo test -q"})),
        step_of("add-task", 9, json!({"wo": "a1", "title": "A bad command",
            "acceptance": "TEST-CHECK: cmd: 'unterminated"})),
        step_of("add-task", 10, json!({"wo": "a1", "title": "An empty command",
            "acceptance": "TEST-CHECK: cmd:"})),
        step_of("add-task", 11, json!({"wo": "a1", "title": "Not a path",
            "acceptance": "TEST-CHECK: cargo"})),
        step_of("add-task", 12, json!({"wo": "a1", "title": "Edits docs/readme.md",
            "acceptance": "SQL-CHECK: SELECT 2"})),
        step_of("add-task", 13, json!({"wo": "a1", "title": "Edits core/x.py",
            "description": "and nothing else", "acceptance": "SQL-CHECK: SELECT 3"})),
        step_of("add-task", 14, json!({"wo": "a1", "title": "Edits src/none.rs and tests/a.py",
            "acceptance": "SQL-CHECK: SELECT 4"})),
        step_of("add-task", 15, json!({"wo": "a2", "title": "Edits core/x.py, with no boundary",
            "acceptance": "SQL-CHECK: SELECT 5"})),
        step_of("add-task", 16, json!({"wo": "a2", "title": "Claims",
            "description": "There is no caller for this path. It does not exist anywhere.",
            "acceptance": "SQL-CHECK: SELECT 6"})),
        step_of("add-task", 17, json!({"wo": "a2", "title": "Claims, declared",
            "description": "Nothing checks the output, and 12 of 40 runs differ.",
            "why": "an operator reads the output and says whether it looks right"})),
        step_of("add-task", 18, json!({"wo": "ghost", "title": "No such work order",
            "acceptance": "SQL-CHECK: SELECT 7"})),
        step_of("add-task", 22, json!({"wo": "a1", "title": "Edits tests/core/y.py",
            "acceptance": "SQL-CHECK: SELECT 9"})),
        step_of("add-task", 23, json!({"wo": "a2", "title": "Note one",
            "description": "The author's note says there is no caller here.",
            "acceptance": "SQL-CHECK: SELECT 10"})),
        step_of("add-task", 24, json!({"wo": "a2", "title": "Note two",
            "description": "The note \"there is no caller here\" is quoted, not made.",
            "acceptance": "SQL-CHECK: SELECT 11"})),
        // With `project` given for a work order that is not there, Python files the task and its
        // projection then fails on the foreign key, logging a warning to stderr. The port does
        // not log projection failures, so that case is not recorded here.
    ]});
    check("add_task_admission", &scenario, door);
}
