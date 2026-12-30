//! Rule `tests-run-by-a-different-agent`: what the port declines so that the Python close, which
//! alone compares a check's runner with a work order's authors, is the one that certifies.
//!
//! Its own test binary: it sets `DS_RUN_ID` for the process, which would leak into the parity
//! tests if they shared one.

mod common;

use std::path::Path;
use std::sync::Mutex;
use std::time::Duration;

use common::Home;
use ds_checks::main_ci::{Proc, Spawn, Subprocess};
use ds_doors::close::{self, Unported};
use ds_doors::start;
use ds_doors::tasks;
use ds_doors::{DoorError, Env};

/// Tests share one process environment, so the one that sets `DS_RUN_ID` runs alone.
static ENV: Mutex<()> = Mutex::new(());

struct NoProcess;

impl Subprocess for NoProcess {
    fn run(
        &self,
        _argv: &[String],
        _cwd: Option<&Path>,
        _timeout: Duration,
        _extra_env: &[(&str, &str)],
    ) -> Result<Proc, Spawn> {
        Err(Spawn::NotFound)
    }
}

fn seed(h: &Home, criteria: &str) {
    let conn = rusqlite::Connection::open(h.db()).unwrap();
    for sql in [
        "INSERT INTO business_projects (project_id, name, description, status, created_at, \
         updated_at) VALUES ('p1', 'P', 'd', 'active', 'x', 'x')".to_string(),
        "INSERT INTO business_milestones (milestone_id, project_id, title, description, status, \
         created_at, updated_at, order_index) VALUES ('m1', 'p1', 't', 'd', 'pending', 'x', 'x', 1)"
            .to_string(),
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, status, \
         created_at, description, work_order_type, updated_at) VALUES ('w1', 'p1', 'm1', 't', \
         'pushed', 'x', 'a description that is long enough to pass the length floor ok', \
         'documentation', 'x')"
            .to_string(),
        format!(
            "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description, \
             status, created_at, updated_at, acceptance_criteria) VALUES ('t1', 'w1', 'p1', 'T', \
             'd', 'pending', 'x', 'x', '{criteria}')"
        ),
    ] {
        conn.execute(&sql, []).unwrap();
    }
}

fn close_refusal(h: &Home, env: &Env) -> Option<String> {
    let src = h.root.join("src");
    let checks = ds_checks::Options::default();
    let opts = close::Options {
        source_root: &src,
        planning_root: None,
        unported: Unported::default(),
        runner: &NoProcess,
        checks: &checks,
        actor: None,
        certify_on_authored_checks: false,
    };
    match close::close_work_order(env, "w1", &opts) {
        Err(DoorError::Refused(why)) => Some(why),
        _ => None,
    }
}

#[test]
fn the_doors_that_decide_who_authored_work_decline_inside_a_launched_run() {
    let _alone = ENV.lock().unwrap_or_else(|e| e.into_inner());
    let h = common::new_home();
    let env = common::port_env(&h);
    seed(&h, "SQL-CHECK: SELECT 1");
    let src = h.root.join("src");
    let start_opts = start::Options {
        source_root: &src,
        cwd: &src,
        in_sequence: false,
        accept_structure: None,
        checkout: None,
        actor: None,
    };
    let before = common::snapshot(&h);

    std::env::set_var("DS_RUN_ID", "r-author");
    for refusal in [
        tasks::start_task(&env, "w1", "t1", None).map(|_| ()),
        tasks::mark_task_done(&env, "w1", "t1", None).map(|_| ()),
        start::start_work_order(&env, "w1", &start_opts).map(|_| ()),
    ] {
        match refusal {
            Err(DoorError::Refused(why)) => assert!(why.contains("launched run"), "{why}"),
            other => panic!("expected a refusal, got {other:?}"),
        }
    }
    let why = close_refusal(&h, &env).expect("close declines inside a launched run");
    assert!(why.contains("launched run"), "{why}");
    assert_eq!(common::snapshot(&h), before, "a refusal writes nothing");

    std::env::remove_var("DS_RUN_ID");
}

#[test]
fn a_work_order_that_registers_a_test_or_sql_check_is_the_python_closes() {
    let _alone = ENV.lock().unwrap_or_else(|e| e.into_inner());
    for criteria in ["TEST-CHECK: cmd: git --version", "SQL-CHECK: SELECT 1"] {
        let h = common::new_home();
        let env = common::port_env(&h);
        seed(&h, criteria);
        let before = common::snapshot(&h);

        let why = close_refusal(&h, &env).expect("an authored check is compared by Python");
        assert!(why.contains("SQL-CHECK"), "{criteria}: {why}");
        assert_eq!(common::snapshot(&h), before, "a refusal writes nothing");
    }
}
