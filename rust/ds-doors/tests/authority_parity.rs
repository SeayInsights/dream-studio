//! Parity between the Python `ds client | profile | project | milestone | design-brief | task`
//! commands and this crate's [`ds_doors::cli`].
//!
//! Each scenario is a fresh home at the head schema. Its steps are `ds` command lines (run
//! through the real Python CLI entry for the reference, through `cli::answer` for the port) on a
//! pinned clock and pinned ids, with rows seeded between them where a command needs a project
//! or a work order that no ported command creates. After each command the printed text, stderr,
//! exit code, the rows of the tables the commands touch and the spool must equal what Python
//! did (recorded once in `tests/golden/` by `rust/tools/regen-golden.sh`). A step marked
//! `expect: decline` is not run by the reference: the port must decline it (Python answers it),
//! and nothing may change.

mod common;

use common::{check, git_step, seed_project, sql_step, write_step, DoorRun, Home};
use ds_doors::cli::{self, Outcome};
use ds_doors::{DoorError, Env};
use serde_json::{json, Value};

const EXTRA: &[(&str, &str)] = &[
    ("business_projects", "project_id"),
    ("business_clients", "client_id"),
    ("business_profiles", "profile_id"),
    ("business_design_briefs", "brief_id"),
];

fn door(env: &Env, h: &Home, step: &Value) -> Result<DoorRun, DoorError> {
    let root = h.root.to_string_lossy().into_owned();
    let argv: Vec<String> = step["argv"]
        .as_array()
        .unwrap()
        .iter()
        .map(|a| a.as_str().unwrap().replace("{ROOT}", &root))
        .collect();
    let expect_decline = step["expect"] == json!("decline");
    match cli::answer(env, &argv) {
        Outcome::Declined(why) => {
            assert!(expect_decline, "{argv:?} was declined: {why}");
            Ok((vec![], vec![], 0))
        }
        Outcome::Answered(a) => {
            assert!(!expect_decline, "{argv:?} should have been declined");
            let mut docs = vec![json!(a.stdout)];
            if let Some(files) = step["files"].as_array() {
                let mut m = serde_json::Map::new();
                for f in files {
                    let rel = f.as_str().unwrap();
                    let text = std::fs::read(h.root.join(rel))
                        .ok()
                        .map(|b| String::from_utf8(b).unwrap().replace("\r\n", "\n"));
                    m.insert(
                        rel.to_string(),
                        text.map(|t| json!(t)).unwrap_or(Value::Null),
                    );
                }
                docs.push(Value::Object(m));
            }
            Ok((docs, a.stderr.lines().map(String::from).collect(), a.code))
        }
    }
}

fn at(n: u32) -> String {
    format!("2030-01-01T00:{:02}:{:02}+00:00", n / 60, n % 60)
}

fn ds(n: u32, argv: &[&str]) -> Value {
    json!({"kind": "door", "name": "ds", "at": at(n), "argv": argv})
}

fn ds_files(n: u32, argv: &[&str], files: &[&str]) -> Value {
    json!({"kind": "door", "name": "ds", "at": at(n), "argv": argv, "files": files})
}

fn ds_declined(n: u32, argv: &[&str]) -> Value {
    json!({"kind": "door", "name": "ds", "at": at(n), "argv": argv, "expect": "decline"})
}

/// The migrations seed the default client with the time they ran; pin it so a snapshot is a
/// function of the scenario.
fn pin_seeded_rows() -> Value {
    sql_step(
        "UPDATE business_clients SET created_at = '2029-01-01T00:00:00+00:00', \
         updated_at = '2029-01-01T00:00:00+00:00'",
        vec![],
    )
}

fn scenario(steps: Vec<Value>) -> Value {
    let mut all = vec![pin_seeded_rows()];
    all.extend(steps);
    json!({
        "tables_extra": EXTRA.iter().map(|(t, o)| json!([t, o])).collect::<Vec<_>>(),
        "steps": all,
    })
}

fn run(name: &str, steps: Vec<Value>) {
    check(name, &scenario(steps), door);
}

const PROJECT: &str = "11111111-1111-4111-8111-111111111111";
const OTHER_PROJECT: &str = "22222222-2222-4222-8222-222222222222";
/// The first project `register` creates in the project scenario: ids count up from 1, and the
/// scenario's first command (a client create) took 1.
const ALPHA: &str = "00000000-0000-0000-0000-000000000002";
const FIRST_MS: &str = "00000000-0000-0000-0000-000000000002";
const SECOND_MS: &str = "00000000-0000-0000-0000-000000000004";
const THIRD_MS: &str = "00000000-0000-0000-0000-000000000006";
const SECOND_PROFILE: &str = "00000000-0000-0000-0000-000000000006";

#[test]
fn client_group() {
    let mut steps = seed_project(PROJECT, None);
    steps.extend([
        ds(
            1,
            &[
                "client",
                "create",
                "--name",
                "Acme Corp",
                "--description",
                "The first client",
            ],
        ),
        // A name with nothing sluggable: the id is the first eight hex digits of a uuid.
        ds(2, &["client", "create", "--name", "!!!"]),
        ds(
            3,
            &["client", "create", "--name", "Z\u{fc}rich & S\u{f6}hne"],
        ),
        ds(
            4,
            &["client", "create", "--name=Equals Form", "--description="],
        ),
        ds(5, &["client", "create", "--name", "Acme Corp"]),
        ds(6, &["client", "list"]),
        ds(7, &["client", "show", "acme-corp"]),
        ds(8, &["client", "show", "nobody"]),
        ds(9, &["client", "attach", PROJECT, "--client", "acme-corp"]),
        ds(10, &["client", "show", "acme-corp"]),
        ds(
            11,
            &[
                "client",
                "attach",
                "no-such-project",
                "--client",
                "acme-corp",
            ],
        ),
        ds(12, &["client", "archive", "acme-corp"]),
        ds(13, &["client", "list"]),
        ds(14, &["client", "list", "--include-archived"]),
        ds(15, &["client", "delete", "equals-form"]),
        ds(16, &["client", "archive", "never-created"]),
        ds(17, &["client", "list", "--include-archived"]),
        ds(18, &["client", "detach", PROJECT]),
        ds(19, &["client", "show", "seayinsights"]),
        // Left to Python: the commands that read the analytics store and the transcripts.
        ds_declined(20, &["client", "cost"]),
        ds_declined(21, &["client", "backfill-events"]),
        ds_declined(
            22,
            &[
                "client",
                "fit-check",
                "--client",
                "acme-corp",
                "--title",
                "x",
            ],
        ),
    ]);
    run("authority_client", steps);
}

#[test]
fn profile_group() {
    let steps = vec![
        ds(1, &["profile", "show"]),
        ds(2, &["profile", "list"]),
        ds(
            3,
            &["profile", "create", "--name", "Main", "--client", "nobody"],
        ),
        ds(4, &["client", "create", "--name", "Acme"]),
        ds(5, &["client", "create", "--name", "Beta"]),
        ds(
            6,
            &["profile", "create", "--name", "Main", "--client", "acme"],
        ),
        ds(
            7,
            &[
                "profile",
                "create",
                "--name",
                "Second",
                "--client",
                "beta",
                "--claude-config-dir",
                "/cfg/second",
                "--mcp-client-name",
                "second-mcp",
            ],
        ),
        ds(8, &["profile", "list"]),
        ds(9, &["profile", "show"]),
        ds(10, &["profile", "switch", SECOND_PROFILE]),
        ds(11, &["profile", "switch", "no-such-profile"]),
        ds(12, &["profile", "list"]),
        ds(13, &["profile", "show"]),
    ];
    run("authority_profile", steps);
}

fn dir_with_git(rel: &str, remote: Option<&str>) -> Vec<Value> {
    let mut v = vec![
        write_step(&format!("{rel}/README.md"), "a project\n"),
        git_step(rel, &["init", "-q"]),
    ];
    if let Some(url) = remote {
        v.push(git_step(rel, &["remote", "add", "origin", url]));
    }
    v
}

#[test]
fn project_group() {
    let mut steps = dir_with_git("proj_alpha", Some("https://example.com/alpha.git"));
    steps.extend(dir_with_git("proj_beta", None));
    steps.push(write_step("proj_plain/notes.txt", "no git here\n"));
    steps.push(write_step("proj_file.txt", "not a directory\n"));
    // A directory that already carries another project's marker: Python refuses to overwrite it
    // and logs a diagnostic; the port declines instead.
    steps.push(write_step(
        "proj_taken/.dream-studio-project",
        "{\"project_id\": \"someone-else\"}",
    ));
    steps.extend([
        ds(1, &["client", "create", "--name", "Acme"]),
        ds_files(
            2,
            &[
                "project",
                "register",
                "--name",
                "Alpha",
                "--path",
                "{ROOT}/proj_alpha",
            ],
            &["proj_alpha/.dream-studio-project"],
        ),
        // The same path again: the existing project, not a second one.
        ds(
            3,
            &[
                "project",
                "register",
                "--name",
                "Alpha Again",
                "--path",
                "{ROOT}/proj_alpha",
            ],
        ),
        ds_files(
            4,
            &[
                "project",
                "register",
                "--name",
                "Beta",
                "--description",
                "Second project",
                "--path",
                "{ROOT}/proj_beta",
                "--client",
                "acme",
            ],
            &["proj_beta/.dream-studio-project"],
        ),
        ds(
            5,
            &[
                "project",
                "onboard",
                "{ROOT}/proj_plain",
                "--description",
                "Plain dir",
                "--plan",
            ],
        ),
        ds_files(
            6,
            &[
                "project",
                "onboard",
                "{ROOT}/proj_plain",
                "--description",
                "Plain dir",
            ],
            &["proj_plain/.dream-studio-project"],
        ),
        ds(
            7,
            &[
                "project",
                "onboard",
                "{ROOT}/proj_file.txt",
                "--description",
                "A file",
            ],
        ),
        ds(
            8,
            &[
                "project",
                "onboard",
                "{ROOT}/proj_alpha",
                "--description",
                "Already there",
                "--name",
                "Renamed",
            ],
        ),
        ds(9, &["project", "list"]),
        ds(10, &["project", "list", "--status", "all"]),
        ds(11, &["project", "list", "--client", "acme"]),
        ds(12, &["project", "list", "--by-client"]),
        ds(13, &["project", "status", ALPHA]),
        ds(14, &["project", "status", "nope"]),
        ds(15, &["project", "deactivate", ALPHA]),
        ds(16, &["project", "list"]),
        ds(17, &["project", "list", "--status", "paused"]),
        ds(18, &["project", "set-active", ALPHA]),
        ds(19, &["project", "set-active", "nope"]),
        ds(20, &["project", "deactivate", "nope"]),
        ds_declined(
            21,
            &[
                "project",
                "register",
                "--name",
                "Taken",
                "--path",
                "{ROOT}/proj_taken",
            ],
        ),
        ds_declined(
            22,
            &[
                "project",
                "register",
                "--name",
                "Nowhere",
                "--path",
                "{ROOT}/proj_missing",
            ],
        ),
        ds_declined(23, &["project", "start", ALPHA]),
        ds_declined(24, &["project", "next", ALPHA]),
        ds_declined(25, &["project", "state"]),
    ]);
    run("authority_project", steps);
}

#[test]
fn project_delete_cascades_and_refuses_without_confirm() {
    let mut steps = seed_project(PROJECT, None);
    steps.extend(seed_project(OTHER_PROJECT, None));
    steps.push(common::seed_work_order("wo-1", PROJECT, "Work order one"));
    steps.push(sql_step(
        "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description, \
         status, created_at, updated_at) VALUES ('task-1', 'wo-1', ?, 'Task', 'd', 'created', \
         '2029-12-03T00:00:00+00:00', '2029-12-03T00:00:00+00:00')",
        vec![json!(PROJECT)],
    ));
    steps.extend([
        ds(1, &["design-brief", "create", PROJECT]),
        ds(2, &["project", "delete", PROJECT]),
        ds(3, &["project", "delete", PROJECT, "--confirm"]),
        ds(4, &["project", "status", PROJECT]),
        ds(5, &["project", "delete", PROJECT, "--confirm"]),
        // No dependents: no confirmation needed.
        ds(6, &["project", "delete", "nope"]),
    ]);
    // `seed_project` gives each project a milestone, so the second one has a dependent too.
    steps.push(ds(7, &["project", "delete", OTHER_PROJECT]));
    steps.push(ds(8, &["project", "delete", OTHER_PROJECT, "--confirm"]));
    run("authority_project_delete", steps);
}

#[test]
fn milestone_group() {
    let mut steps = vec![sql_step(
        "INSERT INTO business_projects (project_id, name, description, status, created_at, \
         updated_at) VALUES (?, 'P', 'd', 'active', '2029-12-01T00:00:00+00:00', \
         '2029-12-01T00:00:00+00:00')",
        vec![json!(PROJECT)],
    )];
    let long =
        "What this milestone is for and what it delivers, in enough words to pass the floor.";
    steps.extend([
        ds(
            1,
            &[
                "milestone",
                "create",
                PROJECT,
                "--title",
                "Too short",
                "--description",
                "short",
            ],
        ),
        ds(
            2,
            &[
                "milestone",
                "create",
                "nope",
                "--title",
                "T",
                "--description",
                long,
            ],
        ),
        ds(
            3,
            &[
                "milestone",
                "create",
                PROJECT,
                "--title",
                "First",
                "--description",
                long,
                "--order",
                "2",
            ],
        ),
        ds(
            4,
            &[
                "milestone",
                "create",
                PROJECT,
                "--title",
                "Second",
                "--description",
                long,
            ],
        ),
        ds(
            5,
            &[
                "milestone",
                "create",
                PROJECT,
                "--title",
                "Third",
                "--description",
                long,
            ],
        ),
        ds(6, &["milestone", "list", PROJECT]),
        ds(7, &["milestone", "list", "nope"]),
        // The refused create in step 2 took id 1 before it looked for the project.
        ds(8, &["milestone", "close", FIRST_MS, "--message", ""]),
        ds(
            9,
            &["milestone", "close", FIRST_MS, "--message", "go", "--force"],
        ),
        ds(10, &["milestone", "close", "nope", "--message", "go"]),
        ds(
            11,
            &[
                "milestone",
                "close",
                SECOND_MS,
                "--message",
                "  Shipped it.  ",
            ],
        ),
        ds(12, &["milestone", "close", SECOND_MS, "--message", "again"]),
        // A finished milestone can still be deleted; a deleted one cannot.
        ds(13, &["milestone", "delete", SECOND_MS, "--reason", "x"]),
        ds(14, &["milestone", "delete", THIRD_MS, "--reason", ""]),
        ds(15, &["milestone", "delete", "nope", "--reason", "gone"]),
        ds(
            16,
            &["milestone", "delete", THIRD_MS, "--reason", "Wrong plan"],
        ),
        ds(17, &["milestone", "delete", THIRD_MS, "--reason", "again"]),
        ds(18, &["milestone", "list", PROJECT]),
        ds_declined(19, &["milestone", "close", FIRST_MS]),
        ds_declined(20, &["milestone", "status", FIRST_MS]),
    ]);
    run("authority_milestone", steps);
}

#[test]
fn milestone_delete_with_work_orders_is_declined() {
    let mut steps = seed_project(PROJECT, None);
    steps.push(common::seed_work_order("wo-1", PROJECT, "Open work"));
    steps.push(ds_declined(
        1,
        &[
            "milestone",
            "delete",
            &format!("m-{PROJECT}"),
            "--reason",
            "Wrong plan",
        ],
    ));
    steps.push(ds(2, &["milestone", "list", PROJECT]));
    run("authority_milestone_delete_declined", steps);
}

#[test]
fn design_brief_group() {
    let mut steps = seed_project(PROJECT, None);
    steps.extend([
        ds(1, &["design-brief", "show", PROJECT]),
        ds(2, &["design-brief", "create", "nope"]),
        ds(3, &["design-brief", "create", PROJECT]),
        ds(4, &["design-brief", "create", PROJECT]),
        ds(5, &["design-brief", "show", PROJECT]),
        ds(
            6,
            &[
                "design-brief",
                "update",
                "00000000-0000-0000-0000-000000000001",
                "--field",
                "purpose",
                "--value",
                "Sell things",
            ],
        ),
        ds(
            7,
            &[
                "design-brief",
                "update",
                "00000000-0000-0000-0000-000000000001",
                "--field",
                "bogus",
                "--value",
                "x",
            ],
        ),
        ds(
            8,
            &[
                "design-brief",
                "update",
                "missing",
                "--field",
                "tone",
                "--value",
                "x",
            ],
        ),
        ds(
            9,
            &[
                "design-brief",
                "set-system",
                "00000000-0000-0000-0000-000000000001",
                "neon-chaos",
            ],
        ),
        ds(
            10,
            &[
                "design-brief",
                "set-system",
                "00000000-0000-0000-0000-000000000001",
                "tech-minimal",
            ],
        ),
        ds(11, &["design-brief", "show", PROJECT]),
        ds(12, &["design-brief", "lock", "missing"]),
        ds(
            13,
            &[
                "design-brief",
                "lock",
                "00000000-0000-0000-0000-000000000001",
            ],
        ),
        ds(
            14,
            &[
                "design-brief",
                "lock",
                "00000000-0000-0000-0000-000000000001",
            ],
        ),
        ds(
            15,
            &[
                "design-brief",
                "update",
                "00000000-0000-0000-0000-000000000001",
                "--field",
                "tone",
                "--value",
                "late",
            ],
        ),
        ds(16, &["design-brief", "show", PROJECT]),
        // A locked newest brief: a new draft is created beside it.
        ds(17, &["design-brief", "create", PROJECT]),
        ds(18, &["design-brief", "show", PROJECT]),
        ds_declined(
            19,
            &[
                "design-brief",
                "reviewed-no-change",
                PROJECT,
                "--note",
                "still holds",
            ],
        ),
    ]);
    run("authority_design_brief", steps);
}

#[test]
fn task_group() {
    let mut steps = seed_project(PROJECT, None);
    steps.push(common::seed_work_order("wo-1", PROJECT, "Work order"));
    steps.push(sql_step(
        "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description, \
         status, created_at, updated_at) VALUES ('task-1', 'wo-1', ?, 'Task', 'd', 'created', \
         '2029-12-03T00:00:00+00:00', '2029-12-03T00:00:00+00:00')",
        vec![json!(PROJECT)],
    ));
    steps.extend([
        ds(1, &["task", "active"]),
        ds(2, &["task", "set-active", "nope"]),
        ds(3, &["task", "set-active", "task-1"]),
        ds(4, &["task", "active"]),
        ds(5, &["task", "clear-active"]),
        ds(6, &["task", "clear-active"]),
        ds(7, &["task", "active"]),
        // A stored value that is not the five fields reads as no active task.
        sql_step(
            "INSERT INTO ds_config (key, value, updated_at) VALUES ('runtime.active_task', \
             '{\"task_id\": \"x\"}', '2029-12-03T00:00:00+00:00')",
            vec![],
        ),
        ds(8, &["task", "active"]),
        ds_declined(9, &["task", "list", "wo-1"]),
    ]);
    run("authority_task", steps);
}
