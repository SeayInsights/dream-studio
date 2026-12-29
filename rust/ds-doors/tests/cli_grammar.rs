//! The edges of [`ds_doors::cli`]: the lines it declines (Python reads them its own way) and the
//! guard on the schema version. Nothing here needs Python: a decline is decided before anything
//! is written, which each test checks by looking at the home afterwards.

mod common;

use common::{new_home, port_env};
use ds_doors::cli::{self, Outcome};

fn args(list: &[&str]) -> Vec<String> {
    list.iter().map(|s| s.to_string()).collect()
}

fn declined(list: &[&str]) -> String {
    let h = new_home();
    let env = port_env(&h);
    match cli::answer(&env, &args(list)) {
        Outcome::Declined(why) => {
            let spooled = std::fs::read_dir(h.spool().join("spool"))
                .map(|d| d.count())
                .unwrap_or(0);
            assert_eq!(spooled, 0, "{list:?} was declined after it wrote an event");
            why
        }
        Outcome::Answered(a) => panic!("{list:?} was answered: {a:?}"),
    }
}

fn answered(list: &[&str]) -> cli::Answer {
    let h = new_home();
    let env = port_env(&h);
    match cli::answer(&env, &args(list)) {
        Outcome::Answered(a) => a,
        Outcome::Declined(why) => panic!("{list:?} was declined: {why}"),
    }
}

#[test]
fn the_exact_spelling_is_answered() {
    let a = answered(&["client", "create", "--name", "Acme"]);
    assert_eq!(a.code, 0);
    assert!(a.stdout.contains("\"client_id\": \"acme\""), "{}", a.stdout);
    // `--flag=value` is the other spelling argparse reads the same way.
    assert_eq!(
        answered(&["client", "create", "--name=Acme"]).stdout,
        a.stdout
    );
}

#[test]
fn what_argparse_would_read_differently_is_declined() {
    for line in [
        // an abbreviated flag
        &["client", "create", "--na", "Acme"][..],
        // a value that looks like a flag, and a negative number
        &["client", "create", "--name", "-x"],
        &[
            "milestone",
            "create",
            "p",
            "--title",
            "t",
            "--description",
            "d",
            "--order",
            "-1",
        ],
        // a flag given twice (argparse keeps the last)
        &["client", "create", "--name", "A", "--name", "B"],
        // a missing required flag, a missing value, an extra word, an unknown flag
        &["client", "create"],
        &["client", "create", "--name"],
        &["client", "show", "a", "b"],
        &["client", "show"],
        &["client", "list", "--verbose"],
        &["client", "list", "--include-archived=1"],
        // help
        &["client", "create", "--help"],
        &["client", "-h"],
        // a number that is not plain digits
        &[
            "milestone",
            "create",
            "p",
            "--title",
            "t",
            "--description",
            "d",
            "--order",
            "1_0",
        ],
        &[
            "milestone",
            "create",
            "p",
            "--title",
            "t",
            "--description",
            "d",
            "--order",
            " 1",
        ],
        // a command that is not ported, or not a command
        &["client", "cost"],
        &["client", "nope"],
        &["spool", "ingest"],
        &["client"],
        &[],
    ] {
        let why = declined(line);
        assert!(!why.is_empty(), "{line:?}");
    }
}

#[test]
fn a_path_python_would_spell_for_itself_is_declined() {
    for line in [
        &["project", "register", "--name", "n", "--path", "~/p"][..],
        &[
            "project",
            "register",
            "--name",
            "n",
            "--path",
            "does-not-exist",
        ],
        &["project", "onboard", "~/p", "--description", "d"],
        &["project", "onboard", "does-not-exist", "--description", "d"],
    ] {
        declined(line);
    }
}

#[test]
fn an_active_task_override_is_declined() {
    // The override moves the pointer to a file; the authority row is not where Python keeps it.
    // The scrub takes `DS_*` out of the process the first time it runs; do that before setting
    // the one variable this test means to have.
    common::pin_environment();
    std::env::set_var("DS_ACTIVE_TASK_PATH", "somewhere.json");
    let why = declined(&["task", "active"]);
    std::env::remove_var("DS_ACTIVE_TASK_PATH");
    assert!(why.contains("DS_ACTIVE_TASK_PATH"), "{why}");
}

#[test]
fn an_authority_older_than_the_head_schema_is_declined() {
    let h = new_home();
    let conn = rusqlite::Connection::open(h.db()).unwrap();
    conn.execute(
        "DELETE FROM _schema_version WHERE version = (SELECT MAX(version) FROM _schema_version)",
        [],
    )
    .unwrap();
    drop(conn);
    let env = port_env(&h);
    match cli::answer(&env, &args(&["client", "list"])) {
        Outcome::Declined(why) => assert!(why.contains("schema"), "{why}"),
        other => panic!("{other:?}"),
    }
}

#[test]
fn the_head_schema_the_doors_expect_is_the_latest_migration() {
    let latest = ds_store::latest_migration_version(&ds_golden::migrations_dir()).unwrap();
    assert_eq!(
        cli::HEAD_SCHEMA,
        latest,
        "a migration was added: re-check the doors against it, then move HEAD_SCHEMA"
    );
}
