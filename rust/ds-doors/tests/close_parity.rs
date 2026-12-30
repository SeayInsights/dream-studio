//! Parity between `ds work-order close` (`interfaces/cli/commands/work_order_lifecycle.py`
//! around `core/work_orders/close_main.py::close_work_order`) and `ds_doors::close`.
//!
//! Each scenario seeds a fresh home, runs `close` on a pinned clock with pinned ids, and after
//! each step compares the printed documents, the exit code, standard error, the rows of the
//! tables the door touches, the spool, and the commands `main_ci` was asked, with what the
//! Python code did (recorded once in `tests/golden/` by `rust/tools/regen-golden.sh`).
//!
//! What Python would do and the port refuses (an inline review, `--force`, a bound checkout, a
//! pack type) cannot be compared with a run of Python, and is asserted on its own below.

mod common;

use std::cell::RefCell;
use std::path::Path;
use std::time::Duration;

use common::{check, DoorRun, Home};
use ds_checks::main_ci::{Proc, Spawn, Stream, Subprocess};
use ds_doors::close::{self, Unported};
use ds_doors::{DoorError, Env};
use serde_json::{json, Value};

// ---------------------------------------------------------------------------------------
// The door under test
// ---------------------------------------------------------------------------------------

/// What `gh` and `git` answer to `main_ci`, call by call, from the step's script; an exhausted
/// script is `gh` not being installed. The commands asked are kept.
struct Script {
    steps: RefCell<Vec<Value>>,
    calls: RefCell<Vec<Value>>,
}

impl Script {
    fn new(script: &Value) -> Script {
        let mut steps: Vec<Value> = script.as_array().cloned().unwrap_or_default();
        steps.reverse();
        Script {
            steps: RefCell::new(steps),
            calls: RefCell::new(vec![]),
        }
    }
}

impl Subprocess for Script {
    fn run(
        &self,
        argv: &[String],
        cwd: Option<&Path>,
        timeout: Duration,
        _extra_env: &[(&str, &str)],
    ) -> Result<Proc, Spawn> {
        self.calls.borrow_mut().push(json!({
            "argv": argv,
            "cwd": cwd.map(|p| p.to_string_lossy().into_owned()),
            "timeout": timeout.as_secs(),
        }));
        let Some(step) = self.steps.borrow_mut().pop() else {
            return Err(Spawn::NotFound);
        };
        match step.get("raise").and_then(Value::as_str) {
            Some("FileNotFoundError") => return Err(Spawn::NotFound),
            Some("TimeoutExpired") => return Err(Spawn::Timeout),
            Some("OSError") => return Err(Spawn::Os(step["msg"].as_str().unwrap().to_string())),
            Some(other) => panic!("unknown raise {other}"),
            None => {}
        }
        let text = |k: &str| Stream::Text(step[k].as_str().unwrap_or("").to_string());
        Ok(Proc {
            code: step.get("code").map_or(Some(0), Value::as_i64),
            stdout: text("stdout"),
            stderr: text("stderr"),
        })
    }
}

/// `str.splitlines()`: a blank line is an empty entry.
fn lines(text: &str) -> Vec<String> {
    if text.is_empty() {
        return vec![String::new()];
    }
    text.lines().map(String::from).collect()
}

fn door(env: &Env, _h: &Home, step: &Value) -> Result<DoorRun, DoorError> {
    let wo = step["wo"].as_str().unwrap_or("");
    let src = env.cwd.clone().unwrap();
    let script = Script::new(&step["gh"]);
    let checks = ds_checks::Options::default();
    let opts = close::Options {
        source_root: &src,
        planning_root: None,
        unported: Unported::default(),
        runner: &script,
        checks: &checks,
        actor: None,
        certify_on_authored_checks: true,
    };
    let closed = close::close_work_order(env, wo, &opts)?;
    let ok = ds_doors::is_ok(&closed.doc);
    let mut stderr: Vec<String> = closed.stderr_before.iter().flat_map(|l| lines(l)).collect();
    if ok {
        stderr.extend(closed.stderr_after.iter().flat_map(|l| lines(l)));
    }
    let docs = vec![
        closed.doc,
        json!({"gh_calls": script.calls.borrow().clone()}),
    ];
    Ok((docs, stderr, if ok { 0 } else { 1 }))
}

// ---------------------------------------------------------------------------------------
// Scenario steps
// ---------------------------------------------------------------------------------------

const LONG: &str = "A work order that is described at some length so that it reads like one.";
const STAMP: &str = "2029-12-02T00:00:00+00:00";

fn sql(sql: &str, params: Vec<Value>) -> Value {
    json!({"kind": "sql", "sql": sql, "params": params})
}

fn at(n: u32) -> String {
    format!("2030-01-01T00:{:02}:{:02}+00:00", n / 60, n % 60)
}

fn close_step(n: u32, wo: &str, gh: Vec<Value>) -> Value {
    json!({"kind": "door", "name": "close", "at": at(n), "wo": wo, "gh": gh})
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

fn milestone(id: &str, project: &str) -> Value {
    sql(
        "INSERT INTO business_milestones (milestone_id, project_id, title, description, status, \
         created_at, updated_at, order_index) VALUES (?, ?, ?, ?, 'pending', ?, ?, 1)",
        vec![
            json!(id),
            json!(project),
            json!(format!("Milestone {id}")),
            json!("What the milestone delivers"),
            json!("2029-12-01T00:00:00+00:00"),
            json!("2029-12-01T00:00:00+00:00"),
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
    sequence: Option<i64>,
    symptom: Option<&str>,
) -> Value {
    sql(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, \
         status, created_at, description, work_order_type, updated_at, sequence_order, \
         last_updated_at, originating_symptom) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        vec![
            json!(id),
            json!(project),
            json!(milestone),
            json!(format!("Work order {id}")),
            json!(status),
            json!(STAMP),
            json!(LONG),
            json!(ty),
            json!(STAMP),
            sequence.map(|s| json!(s)).unwrap_or(Value::Null),
            json!("2029-12-02 00:00:00"),
            symptom.map(|s| json!(s)).unwrap_or(Value::Null),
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

fn artifact(wo: &str, kind: &str, key: &str, content: &str) -> Value {
    sql(
        "INSERT INTO business_work_order_artifacts (work_order_id, kind, instance_key, content, \
         created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        vec![
            json!(wo),
            json!(kind),
            json!(key),
            json!(content),
            json!(STAMP),
            json!(STAMP),
        ],
    )
}

fn affirmed(wo: &str) -> Value {
    artifact(wo, "impact_affirmation", "", "{\"classes\": []}")
}

/// A stored envelope around `content`, as `ds work-order verify` writes one.
fn envelope(content: &str, sha: Option<&str>) -> String {
    json!({
        "__ds_envelope__": 1,
        "generator": "ds work-order verify",
        "created_at": "2026-12-01T10:00:00+00:00",
        "head_commit_sha": sha,
        "content": content,
    })
    .to_string()
}

fn verdict(wo: &str, content: Value, sha: Option<&str>) -> Value {
    artifact(
        wo,
        "review_verdict",
        "",
        &envelope(&content.to_string(), sha),
    )
}

fn passed() -> Value {
    json!({"passed": true, "summary": "all good"})
}

/// A work order that closes: two complete tasks with a runnable check each, the impact
/// affirmed. `ty` documentation needs no review; other types need a verdict of their own.
fn closable(id: &str, project: &str, milestone: &str, status: &str, ty: &str) -> Vec<Value> {
    vec![
        work_order(id, project, milestone, status, ty, None, None),
        task(
            &format!("{id}-a"),
            id,
            project,
            1,
            "complete",
            Some("SQL-CHECK: SELECT 1"),
        ),
        task(&format!("{id}-b"), id, project, 2, "complete", None),
        affirmed(id),
    ]
}

fn gh_run(conclusion: &str, sha: &str) -> Value {
    json!({"code": 0, "stdout": json!([{
        "status": "completed", "conclusion": conclusion, "headSha": sha,
        "url": "https://github.com/o/r/actions/runs/1", "displayTitle": "Merge #5 (x)"}]).to_string()})
}

fn git(cwd: &str, args: &[&str]) -> Value {
    json!({"kind": "git", "cwd": cwd, "args": args})
}

fn write(path: &str, text: &str) -> Value {
    json!({"kind": "write", "path": path, "text": text})
}

fn commit(dir: &str, file: &str, message: &str) -> Vec<Value> {
    vec![
        write(&format!("{dir}/{file}"), &format!("{message}\n")),
        git(dir, &["add", "-A"]),
        git(dir, &["commit", "-q", "-m", message]),
    ]
}

// ---------------------------------------------------------------------------------------
// Scenarios
// ---------------------------------------------------------------------------------------

#[test]
fn a_clean_close_names_the_next_work_order_or_the_finished_milestone() {
    let mut steps = vec![
        project("p1", None),
        milestone("m1", "p1"),
        milestone("m2", "p1"),
    ];
    steps.extend(closable("c1", "p1", "m1", "pushed", "documentation"));
    steps.extend(closable("c2", "p1", "m2", "ci_issues", "documentation"));
    steps.extend(closable("c3", "p1", "m2", "pushed", "documentation"));
    steps.extend(closable("c4", "p1", "m2", "pushed", "documentation"));
    steps.extend([
        // c1's milestone has these to start next: seq 2 and none, a later one with seq 1
        // is cancelled and is not the next.
        work_order("n1", "p1", "m1", "created", "infrastructure", None, None),
        work_order("n2", "p1", "m1", "created", "infrastructure", Some(7), None),
        work_order(
            "n3",
            "p1",
            "m1",
            "cancelled",
            "infrastructure",
            Some(1),
            None,
        ),
        work_order("n4", "p1", "m1", "created", "infrastructure", Some(2), None),
        // c2, c3 and c4 are the whole of m2: the last one to close finishes it.
        close_step(1, "c1", vec![]),
        close_step(2, "c1", vec![]),
        close_step(3, "c2", vec![]),
        close_step(4, "c3", vec![]),
        close_step(5, "c4", vec![]),
        close_step(6, "ghost", vec![]),
    ]);
    check("close_next_and_milestone", &json!({ "steps": steps }), door);
}

#[test]
fn a_close_that_leaves_the_milestone_open_says_no_next_work_order() {
    let mut steps = vec![project("p1", None), milestone("m1", "p1")];
    steps.extend(closable("c1", "p1", "m1", "pushed", "documentation"));
    steps.extend([
        work_order("b1", "p1", "m1", "blocked", "infrastructure", None, None),
        close_step(1, "c1", vec![]),
    ]);
    check("close_no_next", &json!({ "steps": steps }), door);
}

#[test]
fn every_phase_a_work_order_cannot_close_from_is_refused_before_anything_is_written() {
    let mut steps = vec![project("p1", None), milestone("m1", "p1")];
    let phases = [
        "created",
        "in_progress",
        "in_review",
        "blocked",
        "closed",
        "cancelled",
        "deleted",
    ];
    for (i, status) in phases.iter().enumerate() {
        let id = format!("ph{i}");
        steps.extend(closable(&id, "p1", "m1", status, "documentation"));
        steps.push(close_step(i as u32 + 1, &id, vec![]));
    }
    check("close_phase_refusals", &json!({ "steps": steps }), door);
}

#[test]
fn every_gate_that_blocks_a_close_is_reported_the_way_python_reports_it() {
    let mut steps = vec![project("p1", None), milestone("m1", "p1")];
    steps.extend([
        // Open task, a check that does not hold, no impact affirmation, one task only.
        work_order("g1", "p1", "m1", "pushed", "documentation", None, None),
        task(
            "g1-a",
            "g1",
            "p1",
            1,
            "pending",
            Some("SQL-CHECK: SELECT 1 WHERE 1 = 0"),
        ),
        // The same work order made right a step at a time.
        close_step(1, "g1", vec![]),
        sql(
            "UPDATE business_tasks SET status = 'complete' WHERE task_id = 'g1-a'",
            vec![],
        ),
        close_step(2, "g1", vec![]),
        sql(
            "UPDATE business_tasks SET acceptance_criteria = 'SQL-CHECK: SELECT 1' \
             WHERE task_id = 'g1-a'",
            vec![],
        ),
        close_step(3, "g1", vec![]),
        affirmed("g1"),
        close_step(4, "g1", vec![]),
        // Created by the authority, so the structural invariants apply: one task, one sibling.
        sql(
            "INSERT INTO business_canonical_events (event_id, event_type, event_timestamp, \
             trace, payload, work_order_id, project_id, milestone_id) VALUES ('ce-s1', \
             'work_order.created', ?, ?, '{}', 's1', 'p1', 'm2')",
            vec![
                json!(STAMP),
                json!(json!({"domain": "sdlc", "work_order_id": "s1"}).to_string()),
            ],
        ),
        milestone("m2", "p1"),
        work_order("s1", "p1", "m2", "pushed", "documentation", None, None),
        task(
            "s1-a",
            "s1",
            "p1",
            1,
            "complete",
            Some("SQL-CHECK: SELECT 1"),
        ),
        affirmed("s1"),
        close_step(5, "s1", vec![]),
        artifact(
            "s1",
            "operator_decision",
            "structure_exception",
            "a one-task work order on purpose",
        ),
        close_step(6, "s1", vec![]),
    ]);
    check("close_gate_failures", &json!({ "steps": steps }), door);
}

#[test]
fn the_stored_review_verdict_decides_a_close_that_needs_one() {
    let mut steps = vec![project("p1", None), milestone("m1", "p1")];
    let unreviewable = json!({"passed": false, "unreviewable": true,
        "unreviewable_reason": "the grader hit its session limit"});
    let failed = json!({"passed": false, "summary": "the work is incomplete",
        "correctness": {"violations": [{"file": "a.py", "line": 3, "detail": "wrong branch"}]}});
    // `infrastructure` names the review in its post gate; `data_pipeline` reviews by default.
    for (id, ty) in [("i", "infrastructure"), ("d", "data_pipeline")] {
        let pass = format!("{id}-pass");
        let fail = format!("{id}-fail");
        let unrev = format!("{id}-unrev");
        let unrev_bad = format!("{id}-unrev-bad");
        let hand = format!("{id}-hand");
        for w in [&pass, &fail, &unrev, &unrev_bad, &hand] {
            steps.extend(closable(w, "p1", "m1", "pushed", ty));
            if ty == "data_pipeline" {
                steps.push(artifact(
                    w,
                    "security_scan",
                    "",
                    &envelope("No blocking findings.", None),
                ));
            }
        }
        steps.extend([
            verdict(&pass, passed(), None),
            verdict(&fail, failed.clone(), None),
            verdict(&unrev, unreviewable.clone(), None),
            verdict(&unrev_bad, unreviewable.clone(), None),
            // A verdict with no provenance is not one `verify` wrote.
            artifact(&hand, "review_verdict", "", &passed().to_string()),
            sql(
                "UPDATE business_tasks SET acceptance_criteria = 'SQL-CHECK: SELECT 1 WHERE 1 = 0' \
                 WHERE task_id = ?",
                vec![json!(format!("{unrev_bad}-a"))],
            ),
        ]);
        for (n, w) in [&pass, &fail, &unrev, &unrev_bad, &hand].iter().enumerate() {
            steps.push(close_step(n as u32 + 1, w, vec![]));
        }
    }
    check("close_review_verdicts", &json!({ "steps": steps }), door);
}

#[test]
fn a_gate_that_runs_every_check_reports_each_one_as_telemetry() {
    // `deployment` gates on `all_tests_pass` before the build, which runs every check the work
    // order has (it judges on the TEST-CHECKs, of which there are none): each SQL-CHECK that ran
    // is a `validation.result_recorded` event, and the acceptance-criteria gate then runs and
    // records them again.
    let mut steps = vec![project("p1", None), milestone("m1", "p1")];
    steps.extend(closable("t1", "p1", "m1", "pushed", "deployment"));
    steps.extend([
        artifact(
            "t1",
            "security_scan",
            "",
            &envelope("No blocking findings.", None),
        ),
        verdict("t1", passed(), None),
        task(
            "t1-c",
            "t1",
            "p1",
            3,
            "complete",
            Some("SQL-CHECK: SELECT 0"),
        ),
        task(
            "t1-d",
            "t1",
            "p1",
            4,
            "complete",
            Some("SQL-CHECK: SELECT 'x'\nSQL-CHECK: SELECT 2.5"),
        ),
        close_step(1, "t1", vec![]),
    ]);
    check(
        "close_all_tests_pass_gate",
        &json!({ "steps": steps }),
        door,
    );
}

#[test]
fn a_verdict_graded_before_later_commits_is_stale_and_is_not_refreshed() {
    let mut steps = vec![
        git("src", &["init", "-q", "-b", "main"]),
        project("p1", Some("{ROOT}/src")),
        milestone("m1", "p1"),
    ];
    steps.extend(commit("src", "a.txt", "base"));
    for (id, ty) in [
        ("st-i", "infrastructure"),
        ("st-d", "data_pipeline"),
        ("st-ok", "infrastructure"),
    ] {
        steps.extend(closable(id, "p1", "m1", "pushed", ty));
        if ty == "data_pipeline" {
            steps.push(artifact(
                id,
                "security_scan",
                "",
                &envelope("No blocking findings.", None),
            ));
        }
        steps.push(verdict(id, passed(), Some("{REV:src:HEAD}")));
    }
    steps.extend(commit("src", "b.txt", "work for st-i and st-d"));
    steps.extend(commit("src", "c.txt", "an unrelated change"));
    steps.extend([
        close_step(1, "st-i", vec![]),
        close_step(2, "st-d", vec![]),
        // No commit names st-ok, so its verdict is current.
        close_step(3, "st-ok", vec![]),
    ]);
    check("close_stale_verdict", &json!({ "steps": steps }), door);
}

#[test]
fn an_escalated_work_order_must_pass_its_review_whatever_else_holds() {
    let mut steps = vec![project("p1", None), milestone("m1", "p1")];
    let unreviewable = json!({"passed": false, "unreviewable": true});
    for w in ["e1", "e2", "e3"] {
        steps.extend(closable(w, "p1", "m1", "pushed", "infrastructure"));
    }
    steps.extend([
        verdict("e1", unreviewable.clone(), None),
        verdict("e2", passed(), None),
        verdict("e3", unreviewable, None),
        sql(
            "INSERT INTO ds_escalations (work_order_id, escalation_level, retry_count) \
             VALUES ('e1', 1, 2)",
            vec![],
        ),
        sql(
            "INSERT INTO ds_escalations (work_order_id, escalation_level, retry_count) \
             VALUES ('e2', 2, 0)",
            vec![],
        ),
        sql(
            "INSERT INTO ds_escalations (work_order_id, escalation_level, retry_count) \
             VALUES ('e3', 0, 0)",
            vec![],
        ),
        close_step(1, "e1", vec![]),
        close_step(2, "e2", vec![]),
        close_step(3, "e3", vec![]),
    ]);
    check("close_escalation", &json!({ "steps": steps }), door);
}

#[test]
fn a_task_completed_in_the_spool_counts_before_the_gates_read_the_tasks() {
    let event = json!({
        "event_id": "evt-f1-b", "event_type": "task.completed",
        "timestamp": "2029-12-04T00:00:00+00:00", "schema_version": 1, "session_id": null,
        "project_id": null, "severity": "info", "confidence": "exact",
        "trace": {"domain": "sdlc", "project_id": "p1", "milestone_id": "m1",
                  "work_order_id": "f1", "task_id": "f1-b",
                  "attribution_status": "fully_attributed"},
        "payload": {"task_id": "f1-b", "work_order_id": "f1", "tasks_remaining": 0},
        "source_type": "confirmed", "raw_prompt_retained": false,
        "raw_tool_output_retained": false,
    });
    let mut steps = vec![project("p1", None), milestone("m1", "p1")];
    steps.extend([
        work_order("f1", "p1", "m1", "pushed", "documentation", None, None),
        task(
            "f1-a",
            "f1",
            "p1",
            1,
            "complete",
            Some("SQL-CHECK: SELECT 1"),
        ),
        task("f1-b", "f1", "p1", 2, "in_progress", None),
        affirmed("f1"),
        json!({"kind": "spool", "name": "evt-f1-b", "event": event}),
        close_step(1, "f1", vec![]),
    ]);
    check("close_flushes_the_spool", &json!({ "steps": steps }), door);
}

#[test]
fn the_originating_symptom_is_rerun_and_shown() {
    let mut steps = vec![project("p1", None), milestone("m1", "p1")];
    let symptoms = [
        ("y1", Some("SQL-CHECK: SELECT 1")),
        ("y2", Some("the symptom, as the operator saw it")),
        ("y3", Some("SQL-CHECK: SELECT 1 WHERE 1 = 0")),
        (
            "y4",
            Some("SQL-CHECK: SELECT COUNT(*) = 4 FROM business_tasks\nand some prose after"),
        ),
        ("y5", Some("BAD-CHECK: whatever")),
        ("y6", None),
        ("y7", Some("SQL-CHECK: SELECT COUNT(*) FROM no_such_table")),
    ];
    for (i, (id, symptom)) in symptoms.iter().enumerate() {
        steps.extend([
            work_order(id, "p1", "m1", "pushed", "documentation", None, *symptom),
            task(
                &format!("{id}-a"),
                id,
                "p1",
                1,
                "complete",
                Some("SQL-CHECK: SELECT 1"),
            ),
            task(&format!("{id}-b"), id, "p1", 2, "complete", None),
            affirmed(id),
            close_step(i as u32 + 1, id, vec![]),
        ]);
    }
    check("close_symptom", &json!({ "steps": steps }), door);
}

#[test]
fn a_red_main_blocks_the_close_and_an_unknown_one_does_not() {
    let mut steps = vec![
        git("src", &["init", "-q", "-b", "main"]),
        git("other", &["init", "-q", "-b", "main"]),
        project("red", Some("{ROOT}/src")),
        project("elsewhere", Some("{ROOT}/other")),
        project("plain", None),
        project("nowhere", Some("{ROOT}/missing")),
        milestone("mr", "red"),
        milestone("me", "elsewhere"),
        milestone("mp", "plain"),
        milestone("mn", "nowhere"),
    ];
    steps.extend(commit("src", "a.txt", "base"));
    steps.extend(commit("other", "a.txt", "base"));
    for (w, p, m) in [
        ("r1", "red", "mr"),
        ("r2", "red", "mr"),
        ("r3", "red", "mr"),
        ("r4", "red", "mr"),
        ("e1", "elsewhere", "me"),
        ("e2", "elsewhere", "me"),
        ("p1", "plain", "mp"),
        ("p2", "plain", "mp"),
        ("n1", "nowhere", "mn"),
    ] {
        steps.extend(closable(w, p, m, "pushed", "documentation"));
    }
    let green = gh_run("success", "abc");
    let red = gh_run("failure", "a1b2c3d4e5f6");
    let included = json!({"code": 0});
    steps.extend([
        // The project's own checkout is red: refused, and the advisory is never reached.
        close_step(1, "r1", vec![red.clone(), included.clone()]),
        // Green in the project's checkout, then the source checkout's advisory is red.
        close_step(2, "r2", vec![green.clone(), red.clone(), included.clone()]),
        // `gh` is not installed: unknown, which does not block.
        close_step(3, "r3", vec![]),
        // A rate limit answers with garbage: unknown as well.
        close_step(
            4,
            "r4",
            vec![
                json!({"code": 1, "stderr": "HTTP 403: API rate limit exceeded"}),
                json!({"code": 0, "stdout": "not json"}),
            ],
        ),
        // The project is a different checkout from the one Dream Studio lives in.
        close_step(5, "e1", vec![red.clone(), included.clone()]),
        close_step(6, "e2", vec![green.clone(), green.clone()]),
        // No recorded checkout (or not a checkout): only the advisory asks.
        close_step(7, "p1", vec![red.clone(), included]),
        close_step(8, "p2", vec![green.clone()]),
        close_step(9, "n1", vec![red]),
    ]);
    check("close_main_ci", &json!({ "steps": steps }), door);
}

#[test]
fn the_close_carries_the_advisories_it_has_to_say() {
    let mut steps = vec![project("p1", None), milestone("m1", "p1")];
    // A review that certified by reading, an attach-loop warning, prose criteria, a ledger.
    let read_only = json!({"passed": true, "summary": "read it",
        "test_execution": {"basis": "none_registered"},
        "attachment_pressure": "3 gap tasks attached to this work order"});
    let not_run = json!({"passed": true, "summary": "read it",
        "test_execution": {"basis": "not_run_at_verify", "registered": 2}});
    for w in ["a1", "a2", "a3"] {
        steps.push(work_order(
            w,
            "p1",
            "m1",
            "pushed",
            "documentation",
            None,
            None,
        ));
        steps.extend([
            task(
                &format!("{w}-a"),
                w,
                "p1",
                1,
                "complete",
                Some("SQL-CHECK: SELECT 1"),
            ),
            task(
                &format!("{w}-b"),
                w,
                "p1",
                2,
                "complete",
                Some("the page reads well"),
            ),
            task(&format!("{w}-c"), w, "p1", 3, "complete", None),
            affirmed(w),
        ]);
    }
    steps.extend([
        verdict("a1", read_only, None),
        verdict("a2", not_run, None),
        artifact(
            "a1",
            "report",
            "unverified_risks",
            &json!({"unverified": [{"risk": "a race nobody timed", "why": "no clock"}],
                    "verified_at": "2026-12-01T10:00:00+00:00"})
            .to_string(),
        ),
        write(
            "src/.planning/work-orders/a2/unverified-risks.json",
            "{ not json",
        ),
        close_step(1, "a1", vec![]),
        close_step(2, "a2", vec![]),
        close_step(3, "a3", vec![]),
    ]);
    check("close_advisories", &json!({ "steps": steps }), door);
}

#[test]
fn the_boundary_is_stamped_and_the_commits_are_claimed_before_the_close() {
    let mut steps = vec![
        git("src", &["init", "-q", "-b", "main"]),
        project("p1", Some("{ROOT}/src")),
        milestone("m1", "p1"),
    ];
    steps.extend(commit("src", "a.txt", "base"));
    for w in ["b1", "b2"] {
        steps.extend(closable(w, "p1", "m1", "pushed", "documentation"));
    }
    steps.push(artifact(
        "b1",
        "report",
        "delivery_boundary",
        &json!({"work_order_id": "b1", "start_commit": "{REV:src:HEAD}",
                "started_at": STAMP, "repo_root": null, "checkout_bound": false})
        .to_string(),
    ));
    steps.extend(commit("src", "b.txt", "work for b1"));
    steps.extend(commit("src", "c.txt", "more work for b1"));
    steps.extend(closable("b3", "p1", "m1", "pushed", "documentation"));
    steps.push(artifact(
        "b3",
        "report",
        "delivery_boundary",
        &json!({"work_order_id": "b3",
                "start_commit": "0123456789abcdef0123456789abcdef01234567",
                "started_at": STAMP, "repo_root": null, "checkout_bound": false})
        .to_string(),
    ));
    steps.extend([
        close_step(1, "b1", vec![]),
        // No boundary was ever stamped for b2: the close says so and goes ahead.
        close_step(2, "b2", vec![]),
        // b3 began at a commit this repository does not have: the claim fails, and says so.
        close_step(3, "b3", vec![]),
    ]);
    check("close_boundary", &json!({ "steps": steps }), door);
}

// ---------------------------------------------------------------------------------------
// What the port refuses
// ---------------------------------------------------------------------------------------

fn seeded_for_refusal(ty: &str, with_verdict: bool) -> (Home, Env) {
    let h = common::new_home();
    let env = common::port_env(&h);
    let conn = rusqlite::Connection::open(h.db()).unwrap();
    for stmt in [
        project("p1", None),
        milestone("m1", "p1"),
        work_order("w1", "p1", "m1", "pushed", ty, None, None),
        task(
            "w1-a",
            "w1",
            "p1",
            1,
            "complete",
            Some("SQL-CHECK: SELECT 1"),
        ),
        task("w1-b", "w1", "p1", 2, "complete", None),
        affirmed("w1"),
    ] {
        conn.execute(
            stmt["sql"].as_str().unwrap(),
            rusqlite::params_from_iter(stmt["params"].as_array().unwrap().iter().map(
                |p| match p {
                    Value::Null => rusqlite::types::Value::Null,
                    Value::Number(n) => rusqlite::types::Value::Integer(n.as_i64().unwrap()),
                    other => rusqlite::types::Value::Text(other.as_str().unwrap().to_string()),
                },
            )),
        )
        .unwrap();
    }
    if with_verdict {
        conn.execute(
            "INSERT INTO business_work_order_artifacts (work_order_id, kind, instance_key, \
             content) VALUES ('w1', 'review_verdict', '', ?)",
            [envelope(&passed().to_string(), None)],
        )
        .unwrap();
    }
    drop(conn);
    (h, env)
}

fn refuse_with(h: &Home, env: &Env, unported: Unported<'_>) -> DoorError {
    let src = h.root.join("src");
    let script = Script::new(&json!([]));
    let checks = ds_checks::Options::default();
    let opts = close::Options {
        source_root: &src,
        planning_root: None,
        unported,
        runner: &script,
        checks: &checks,
        actor: None,
        certify_on_authored_checks: true,
    };
    match close::close_work_order(env, "w1", &opts) {
        Err(e) => e,
        Ok(done) => panic!("expected a refusal, got {}", done.doc),
    }
}

#[test]
fn what_python_does_with_an_llm_or_an_owner_is_refused_with_nothing_written() {
    let (h, env) = seeded_for_refusal("documentation", false);
    let before = common::snapshot(&h);
    let cases: Vec<(&str, Unported<'_>)> = vec![
        (
            "--force",
            Unported {
                force: true,
                ..Default::default()
            },
        ),
        (
            "--skip-verify",
            Unported {
                skip_verify: true,
                ..Default::default()
            },
        ),
        (
            "--owner-answer",
            Unported {
                owner_answer: Some("x"),
                ..Default::default()
            },
        ),
        (
            "--accept-structure",
            Unported {
                accept_structure: Some("a reason that is long enough"),
                ..Default::default()
            },
        ),
        (
            "--message",
            Unported {
                operator_message: Some("done"),
                ..Default::default()
            },
        ),
    ];
    for (flag, unported) in cases {
        match refuse_with(&h, &env, unported) {
            DoorError::Refused(why) => {
                assert!(why.contains(flag), "{flag}: {why}");
                assert!(why.contains("Python"), "{flag}: {why}");
            }
            other => panic!("{flag}: {other}"),
        }
    }
    assert_eq!(common::snapshot(&h), before, "a refusal writes nothing");
}

#[test]
fn a_work_order_that_needs_a_review_nobody_has_run_is_refused_before_the_boundary_is_stamped() {
    for ty in ["infrastructure", "data_pipeline", "api_endpoint"] {
        let (h, env) = seeded_for_refusal(ty, false);
        let before = common::snapshot(&h);
        match refuse_with(&h, &env, Unported::default()) {
            DoorError::Refused(why) => {
                assert!(why.contains("ds work-order verify w1"), "{ty}: {why}");
            }
            other => panic!("{ty}: {other}"),
        }
        assert_eq!(
            common::snapshot(&h),
            before,
            "{ty}: a refusal writes nothing"
        );
    }
    // The same work order, once the verdict exists on disk, is not refused for lack of one.
    let (h, env) = seeded_for_refusal("infrastructure", false);
    let dir = h.root.join("src/.planning/work-orders/w1");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("review-verdict.json"), passed().to_string()).unwrap();
    let src = h.root.join("src");
    let script = Script::new(&json!([]));
    let checks = ds_checks::Options::default();
    let opts = close::Options {
        source_root: &src,
        planning_root: None,
        unported: Unported::default(),
        runner: &script,
        checks: &checks,
        actor: None,
        certify_on_authored_checks: true,
    };
    let mut env = env;
    env.cwd = Some(src.clone());
    let done = close::close_work_order(&env, "w1", &opts).expect("the verdict is on disk");
    assert!(
        done.doc["error"]
            .as_str()
            .is_some_and(|e| e.contains("Gate check failed")),
        "an unenveloped verdict is a gate failure, not a refusal: {}",
        done.doc
    );
}

#[test]
fn the_planning_root_is_where_the_disk_verdict_is_looked_for() {
    let (h, env) = seeded_for_refusal("infrastructure", false);
    let elsewhere = h.root.join("elsewhere");
    let dir = elsewhere.join("work-orders/w1");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("review-verdict.json"), passed().to_string()).unwrap();
    let mut env = env;
    env.cwd = Some(h.root.join("src"));
    let src = h.root.join("src");
    let script = Script::new(&json!([]));
    let checks = ds_checks::Options::default();
    let run = |planning_root: Option<&Path>| {
        let opts = close::Options {
            source_root: &src,
            planning_root,
            unported: Unported::default(),
            runner: &script,
            checks: &checks,
            actor: None,
            certify_on_authored_checks: true,
        };
        close::close_work_order(&env, "w1", &opts)
    };
    assert!(
        matches!(run(None), Err(DoorError::Refused(_))),
        "nothing under ./.planning"
    );
    let done = run(Some(&elsewhere)).expect("the verdict is under --planning-root");
    assert!(done.doc["error"]
        .as_str()
        .is_some_and(|e| e.contains("Gate check failed")));
}

#[test]
fn a_work_order_type_the_port_cannot_know_is_refused() {
    let (h, env) = seeded_for_refusal("a_pack_type", true);
    let before = common::snapshot(&h);
    match refuse_with(&h, &env, Unported::default()) {
        DoorError::Refused(why) => assert!(why.contains("a_pack_type"), "{why}"),
        other => panic!("{other}"),
    }
    assert_eq!(common::snapshot(&h), before, "a refusal writes nothing");
}

#[test]
fn a_work_order_bound_to_a_checkout_is_refused() {
    let (h, env) = seeded_for_refusal("documentation", false);
    rusqlite::Connection::open(h.db())
        .unwrap()
        .execute(
            "INSERT INTO business_work_order_artifacts (work_order_id, kind, instance_key, \
             content) VALUES ('w1', 'report', 'delivery_boundary', ?)",
            [json!({"work_order_id": "w1", "checkout_bound": true,
                    "repo_root": h.root.join("src").to_string_lossy()})
            .to_string()],
        )
        .unwrap();
    let before = common::snapshot(&h);
    match refuse_with(&h, &env, Unported::default()) {
        DoorError::Refused(why) => assert!(why.contains("bound to a checkout"), "{why}"),
        other => panic!("{other}"),
    }
    assert_eq!(common::snapshot(&h), before, "a refusal writes nothing");
}

#[test]
fn a_missing_authority_is_python_s_error_and_not_a_refusal() {
    let h = common::new_home();
    std::fs::remove_file(h.db()).unwrap();
    let env = common::port_env(&h);
    match refuse_with(&h, &env, Unported::default()) {
        DoorError::Runtime(why) => assert!(why.contains("ds migrate init"), "{why}"),
        other => panic!("{other}"),
    }
}

/// A python that runs a TEST-CHECK: `DS_PYTHON`, else whatever answers on the path.
fn usable_python() -> Option<String> {
    ds_golden::hermetic::input("DS_PYTHON")
        .into_iter()
        .chain(["python3", "python", "py"].map(String::from))
        .find(|exe| {
            ds_golden::hermetic::command(exe)
                .args(["-c", "import sys; sys.exit(0)"])
                .output()
                .map(|o| o.status.success())
                .unwrap_or(false)
        })
}

#[test]
fn a_test_check_that_ran_is_what_silences_the_execution_caveat() {
    let Some(exe) = usable_python() else {
        eprintln!("note: no python on this machine; the executed-TEST-CHECK close did not run");
        return;
    };
    let exe = exe.replace('\\', "/");
    let ran = format!("TEST-CHECK: cmd: \"{exe}\" -c \"print(1)\"");
    // A review that certified by reading says so unless the close itself ran the checks.
    let not_run = json!({"passed": true, "summary": "read it",
        "test_execution": {"basis": "not_run_at_verify", "registered": 1}});
    let (h, _env) = seeded_for_refusal("infrastructure", false);
    let conn = rusqlite::Connection::open(h.db()).unwrap();
    conn.execute(
        "INSERT INTO business_work_order_artifacts (work_order_id, kind, instance_key, content) \
         VALUES ('w1', 'review_verdict', '', ?)",
        [envelope(&not_run.to_string(), None)],
    )
    .unwrap();
    let close_once = |criteria: &str| {
        conn.execute(
            "UPDATE business_tasks SET acceptance_criteria = ? WHERE task_id = 'w1-a'",
            [criteria],
        )
        .unwrap();
        conn.execute(
            "UPDATE business_work_orders SET status = 'pushed' WHERE work_order_id = 'w1'",
            [],
        )
        .unwrap();
        let mut env = common::port_env(&h);
        env.cwd = Some(h.root.join("src"));
        let src = h.root.join("src");
        let script = Script::new(&json!([]));
        let checks = ds_checks::Options::default();
        let opts = close::Options {
            source_root: &src,
            planning_root: None,
            unported: Unported::default(),
            runner: &script,
            checks: &checks,
            actor: None,
            certify_on_authored_checks: true,
        };
        close::close_work_order(&env, "w1", &opts).unwrap().doc
    };
    // Whether a check was run by someone other than the work order's authors is compared only
    // by the Python close, so the Rust door declines a TEST-CHECK and leaves it to Python.
    conn.execute(
        "UPDATE business_tasks SET acceptance_criteria = ? WHERE task_id = 'w1-a'",
        [&ran],
    )
    .unwrap();
    let mut env = common::port_env(&h);
    env.cwd = Some(h.root.join("src"));
    let src = h.root.join("src");
    let script = Script::new(&json!([]));
    let checks = ds_checks::Options::default();
    let declined = close::close_work_order(
        &env,
        "w1",
        &close::Options {
            source_root: &src,
            planning_root: None,
            unported: Unported::default(),
            runner: &script,
            checks: &checks,
            actor: None,
            certify_on_authored_checks: false,
        },
    );
    match declined {
        Err(DoorError::Refused(why)) => assert!(why.contains("TEST-CHECK"), "{why}"),
        other => panic!(
            "a TEST-CHECK close must be declined: {:?}",
            other.map(|r| r.doc)
        ),
    }
    let not_executed = close_once("SQL-CHECK: SELECT 1");
    assert_eq!(not_executed["ok"], json!(true), "{not_executed}");
    assert!(
        not_executed["test_execution_warning"]
            .as_str()
            .is_some_and(|w| w.contains("none ran during verify")),
        "no TEST-CHECK ran in the close: {not_executed}"
    );
}

/// Python prints a phase refusal before it looks at who ran a check. A door that declined first
/// would hand the router an exit 78 where Python answers `phase_refused`, and the two would
/// differ on the same work order.
#[test]
fn a_work_order_in_a_phase_it_cannot_close_from_is_refused_before_the_authored_check_decline() {
    let (h, _env) = seeded_for_refusal("infrastructure", false);
    let conn = rusqlite::Connection::open(h.db()).unwrap();
    conn.execute(
        "UPDATE business_tasks SET acceptance_criteria = 'SQL-CHECK: SELECT 1' \
         WHERE task_id = 'w1-a'",
        [],
    )
    .unwrap();
    conn.execute(
        "UPDATE business_work_orders SET status = 'created' WHERE work_order_id = 'w1'",
        [],
    )
    .unwrap();
    drop(conn);
    let mut env = common::port_env(&h);
    env.cwd = Some(h.root.join("src"));
    let src = h.root.join("src");
    let script = Script::new(&json!([]));
    let checks = ds_checks::Options::default();
    let closed = close::close_work_order(
        &env,
        "w1",
        &close::Options {
            source_root: &src,
            planning_root: None,
            unported: Unported::default(),
            runner: &script,
            checks: &checks,
            actor: None,
            certify_on_authored_checks: false,
        },
    )
    .expect("a phase refusal is an answer, not a decline");
    assert_eq!(closed.doc["phase_refused"], json!(true), "{}", closed.doc);
}
