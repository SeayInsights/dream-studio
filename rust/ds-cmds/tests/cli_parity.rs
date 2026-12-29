//! Parity between the Python `ds` CLI and [`ds_cmds`] for `ds config`, `ds diagnostics`,
//! `ds escalation` and `ds status`.
//!
//! Each scenario seeds a fresh home and runs `ds` lines through the port; what they printed
//! (stdout, stderr, exit code) and what they left in the home are compared with what the real
//! Python CLI did on the same scenario when the fixture was recorded (`rust/tools/regen-golden.sh`;
//! see `ds-golden`). A line marked `declines` must make the port return `None` (exit 78 in
//! `ds-rs ds`): Python answers it, and the port must not.

mod common;

use common::{
    check, ds, ds_declines, ds_env, ds_env_declines, escalation_row, normalize, sql, write,
};
use serde_json::{json, Value};
use std::path::Path;

#[test]
fn the_normalizer_hides_only_what_it_names() {
    let home = Path::new("/tmp/h");
    let a = r#"{"p": "/tmp/h", "at": "2026-01-02T03:04:05.123456+00:00", "n": 1}"#;
    let b = r#"{"p": "/tmp/h", "at": "2027-09-09T09:09:09Z", "n": 1}"#;
    assert_eq!(normalize(a, home), normalize(b, home));
    assert_ne!(
        normalize(a, home),
        normalize(&a.replace("\"n\": 1", "\"n\": 2"), home)
    );
    assert_ne!(normalize("resolved", home), normalize("unresolved", home));
    assert_eq!(normalize("2026-01-02 03:04:05", home), "<TS>");
    assert_eq!(normalize("a\r\nb", home), "a\nb");
    // A uuid's first eight characters are hidden only in the rows of the `files list` table.
    let table = "ID        NAME  VER  CATEGORY\n-----\n59fa8c46  blank  1  planning\n";
    assert_eq!(
        normalize(table, home),
        "ID        NAME  VER  CATEGORY\n-----\n<ID8>  blank  1  planning\n"
    );
    // The table ends at the first line that is not a row, and only that header opens one.
    assert_eq!(
        normalize(
            "ID        NAME  VER  CATEGORY\n-----\n59fa8c46  a  1  p\ndone\naaaaaaaa  x\n",
            home
        ),
        "ID        NAME  VER  CATEGORY\n-----\n<ID8>  a  1  p\ndone\naaaaaaaa  x\n"
    );
    let other_header = "ID  OTHER\n-----\n59fa8c46  a\n";
    assert_eq!(normalize(other_header, home), other_header);
    // Anywhere else (a work order id in another table) eight hex digits are left alone.
    for other in ["59fa8c46  blank\nx 59fa8c46  y\n", "aaaaaaaa    outcome\n"] {
        assert_eq!(normalize(other, home), other);
    }
    // Separators after the home are the platform's: a fixture recorded on Windows replays on Linux.
    assert_eq!(
        normalize("/tmp/h\\state\\x.db and /tmp/h/y", home),
        "<HOME>/state/x.db and <HOME>/y"
    );
    assert_eq!(normalize("\"/tmp/h\\\\state\"", home), "\"<HOME>/state\"");
}

#[test]
fn the_cleared_list_is_compared_without_its_order_and_nothing_else() {
    let home = Path::new("/tmp/h");
    let doc = |items: &[&str]| {
        let body: Vec<String> = items.iter().map(|i| format!("    \"{i}\"")).collect();
        format!(
            "{{\n  \"ok\": true,\n  \"cleared\": [\n{}\n  ]\n}}\n",
            body.join(",\n")
        )
    };
    let a = doc(&["empty.jsonl", "cwd-resolver.jsonl", "token-capture.jsonl"]);
    let b = doc(&["cwd-resolver.jsonl", "empty.jsonl", "token-capture.jsonl"]);
    assert_ne!(a, b);
    assert_eq!(normalize(&a, home), normalize(&b, home));
    // A missing, an extra and a renamed entry still differ.
    assert_ne!(
        normalize(&a, home),
        normalize(&doc(&["empty.jsonl", "cwd-resolver.jsonl"]), home)
    );
    assert_ne!(
        normalize(&a, home),
        normalize(
            &doc(&[
                "empty.jsonl",
                "cwd-resolver.jsonl",
                "token-capture.jsonl",
                "x.jsonl"
            ]),
            home
        )
    );
    assert_ne!(
        normalize(&a, home),
        normalize(
            &doc(&["empty.jsonl", "cwd-resolver.jsonl", "token-capture2.jsonl"]),
            home
        )
    );
    // A repeated entry is not collapsed.
    assert_ne!(
        normalize(&a, home),
        normalize(
            &doc(&[
                "empty.jsonl",
                "empty.jsonl",
                "cwd-resolver.jsonl",
                "token-capture.jsonl"
            ]),
            home
        )
    );
    // A different layout, or an order change in any other list, is not hidden.
    assert_ne!(
        normalize(&a, home),
        normalize(&a.replace("    \"", "      \""), home)
    );
    let other = "{\n  \"items\": [\n    \"b\",\n    \"a\"\n  ]\n}\n";
    assert_ne!(
        normalize(other, home),
        normalize("{\n  \"items\": [\n    \"a\",\n    \"b\"\n  ]\n}\n", home)
    );
}

fn scenario(steps: Vec<Value>) -> Value {
    json!({ "steps": steps })
}

fn config_row(key: &str, value: &str, at: &str) -> Value {
    sql(
        "INSERT INTO ds_config (key, value, updated_at) VALUES (?, ?, ?)",
        vec![key.into(), value.into(), at.into()],
    )
}

#[test]
fn config() {
    check(
        "config",
        &scenario(vec![
            ds(&["config", "show"]),
            config_row("eval.friction_threshold", "3", "2026-01-01 00:00:00"),
            config_row(
                "a.first",
                "caf\u{e9} \u{2014} \u{1F600}",
                "2026-01-02 00:00:00",
            ),
            config_row("empty", "", "2026-01-03 00:00:00"),
            ds(&["config", "show"]),
            ds(&["config", "set", "eval.friction_threshold", "5"]),
            ds(&["config", "set", "k.new", "caf\u{e9} \u{1F600}"]),
            ds(&["config", "set", "k.empty", ""]),
            ds(&["config", "show"]),
            ds_declines(&["config", "set", "--ke", "x"]),
            ds_declines(&["config", "set", "only-key"]),
            ds_declines(&["config", "set", "k", "-v"]),
            ds_declines(&["config", "show", "extra"]),
            ds_declines(&["config", "show", "-h"]),
            json!({"kind": "ds", "args": ["config", "show"], "home": false, "declines": true}),
        ]),
    );
}

#[test]
fn diagnostics() {
    let line = |ts: &str, category: &str, extra: &str| {
        format!("{{\"ts\": \"{ts}\", \"category\": \"{category}\", \"source\": \"s\"{extra}}}")
    };
    let token_capture = [
        line(
            "2026-04-01T00:00:03+00:00",
            "failure",
            ", \"details\": {\"m\": \"caf\u{e9}\"}",
        ),
        line("2026-04-01T00:00:01+00:00", "anomaly", ""),
        String::new(),
        "   ".into(),
        line("2026-04-01T00:00:03+00:00", "failure", ", \"n\": 2"),
        "{ not json".into(),
        line("2026-04-01T00:00:09+00:00", "performance", ""),
    ]
    .join("\n")
        + "\n";
    let cwd_resolver = line(
        "2026-04-01T00:00:05+00:00",
        "failure",
        ", \"duration_ms\": 1.5, \"big\": 100000000000000000000, \"tiny\": 1e-7",
    ) + "\n[\"a\", \"list\"]\n";
    check(
        "diagnostics",
        &scenario(vec![
            ds(&["diagnostics", "list"]),
            ds(&["diagnostics", "clear"]),
            write("state/diagnostics/token-capture.jsonl", &token_capture),
            write("state/diagnostics/cwd-resolver.jsonl", &cwd_resolver),
            write("state/diagnostics/notes.txt", "not a log\n"),
            write("state/diagnostics/empty.jsonl", ""),
            ds(&["diagnostics", "list"]),
            ds(&["diagnostics", "list", "--limit", "2"]),
            ds(&["diagnostics", "list", "--limit=0"]),
            ds(&["diagnostics", "list", "--source", "token"]),
            ds(&["diagnostics", "list", "--source", "zzz"]),
            ds(&["diagnostics", "list", "--source", ""]),
            ds(&["diagnostics", "list", "--category", "failure"]),
            ds(&[
                "diagnostics",
                "list",
                "--source",
                "c",
                "--category",
                "failure",
                "--limit",
                "1",
            ]),
            ds_declines(&["diagnostics", "list", "--category", "bogus"]),
            ds_declines(&["diagnostics", "list", "--limit", "-1"]),
            ds_declines(&["diagnostics", "list", "--lim", "2"]),
            ds_declines(&["diagnostics", "clear", "--all"]),
            ds(&["diagnostics", "clear", "--source", "token"]),
            ds(&["diagnostics", "list"]),
            ds(&["diagnostics", "clear"]),
            ds(&["diagnostics", "list"]),
        ]),
    );
}

#[test]
fn diagnostics_with_a_ts_that_is_not_text_is_declined() {
    check(
        "diagnostics_bad_ts",
        &scenario(vec![
            write(
                "state/diagnostics/a.jsonl",
                "{\"ts\": 5, \"category\": \"failure\"}\n{\"ts\": \"2026\", \"category\": \"failure\"}\n",
            ),
            ds_declines(&["diagnostics", "list"]),
        ]),
    );
}

const WO1: &str = "aaaaaaaa-1111-4111-8111-000000000001";
const WO2: &str = "bbbbbbbb-2222-4222-8222-000000000002";
const WO3: &str = "cccccccc-3333-4333-8333-000000000003";

fn esc(wo: &str, kind: &str, status: &str, reason: &str, extra: &str) -> String {
    format!(
        "{{\"type\": \"{kind}\", \"status\": \"{status}\", \"reason\": \"{reason}\", \
         \"work_order_id\": \"{wo}\", \"created_at\": \"2026-03-01T10:00:00+00:00\"{extra}}}"
    )
}

fn seed_escalations() -> Vec<Value> {
    vec![
        escalation_row(
            WO1,
            "retrycap",
            &esc(WO1, "retrycap", "unresolved", "retry cap reached", ""),
            "2026-03-01T10:00:00+00:00",
        ),
        escalation_row(
            WO1,
            "outcome",
            &esc(
                WO1,
                "outcome",
                "unresolved",
                &format!("{} caf\u{e9}", "x".repeat(60)),
                "",
            ),
            "2026-03-02T10:00:00+00:00",
        ),
        escalation_row(
            WO2,
            "retrycap",
            &esc(
                WO2,
                "retrycap",
                "resolved",
                "was stuck",
                ", \"resolved_at\": \"2026-03-03T10:00:00+00:00\", \"resolution_note\": \"done\"",
            ),
            "2026-03-03T10:00:00+00:00",
        ),
        escalation_row(
            WO3,
            "retrycap",
            "this is not json",
            "2026-03-04T10:00:00+00:00",
        ),
        escalation_row(
            "dddddddd-4444-4444-8444-000000000004",
            "outcome",
            "[\"not\", \"an\", \"object\"]",
            "2026-03-05T10:00:00+00:00",
        ),
        escalation_row(
            "eeeeeeee-5555-4555-8555-000000000005",
            "retrycap",
            "",
            "2026-03-06T10:00:00+00:00",
        ),
    ]
}

#[test]
fn escalation() {
    let mut steps = vec![
        ds(&["escalation", "list"]),
        ds(&["escalation", "list", "--all"]),
        ds(&["escalation", "list", "--json"]),
        ds(&["escalation", "status", "no-such-wo"]),
        ds(&["escalation", "resolve", "no-such-wo"]),
    ];
    steps.extend(seed_escalations());
    steps.extend([
        ds(&["escalation", "list"]),
        ds(&["escalation", "list", "--all"]),
        ds(&["escalation", "list", "--json"]),
        ds(&["escalation", "list", "--all", "--json"]),
        ds(&["escalation", "status", WO1]),
        ds(&["escalation", "status", WO2, "--json"]),
        ds(&["escalation", "status", WO3]),
        ds(&["escalation", "status", "no-such-wo"]),
        ds(&["escalation", "status", "no-such-wo", "--json"]),
        ds(&["escalation", "resolve", WO1, "--type", "outcome"]),
        ds(&["escalation", "status", WO1]),
        ds(&[
            "escalation",
            "resolve",
            WO1,
            "--note",
            "fixed by hand \u{2014} caf\u{e9}",
            "--json",
        ]),
        ds(&["escalation", "resolve", WO1]),
        ds(&["escalation", "resolve", WO2]),
        ds(&["escalation", "resolve", WO3]),
        ds(&["escalation", "resolve", "no-such-wo", "--type", "retrycap"]),
        ds(&["escalation", "resolve", "no-such-wo", "--json"]),
        ds(&["escalation", "list", "--all", "--json"]),
        ds_declines(&["escalation", "resolve", WO1, "--type", "other"]),
        ds_declines(&["escalation", "status"]),
        ds_declines(&["escalation", "list", "--nope"]),
    ]);
    check("escalation", &scenario(steps));
}

#[test]
fn escalation_with_a_field_python_prints_as_it_is_is_declined() {
    let odd = escalation_row(
        "ffffffff-6666-4666-8666-000000000006",
        "outcome",
        "{\"type\": \"outcome\", \"status\": \"unresolved\", \"reason\": 7}",
        "2026-03-07T10:00:00+00:00",
    );
    check(
        "escalation_odd",
        &scenario(vec![odd, ds_declines(&["escalation", "list"])]),
    );
}

#[test]
fn status() {
    check(
        "status",
        &scenario(vec![
            ds_env(&["status"], json!({"DREAM_STUDIO_SOURCE_ROOT": "{HOME}"})),
            // The source root is Python's code root when the environment names none.
            ds_declines(&["status"]),
            ds_env_declines(
                &["status", "x"],
                json!({"DREAM_STUDIO_SOURCE_ROOT": "{HOME}"}),
            ),
        ]),
    );
}

/// Python's creation and lost-authority guards decide a home with no usable authority; the
/// port must leave every command that needs one to Python (nothing is created or written).
#[test]
fn a_home_with_no_authority_is_left_to_python() {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path().to_string_lossy().into_owned();
    let var = |name: &str| (name == "DREAM_STUDIO_SOURCE_ROOT").then(|| home.clone());
    let stdin = Vec::new;
    let ctx = ds_cmds::Ctx {
        var: &var,
        cwd: dir.path().to_path_buf(),
        now: &ds_cmds::live::now,
        new_id: &ds_cmds::live::new_id,
        stdin: &stdin,
    };
    let run = |extra: &[&str]| {
        let mut args = vec!["--home".to_string(), home.clone()];
        args.extend(extra.iter().map(|s| s.to_string()));
        ds_cmds::answer(&args, &ctx)
    };
    for line in [
        &["status"][..],
        &["escalation", "list"],
        &["escalation", "status", "wo"],
        &["escalation", "resolve", "wo"],
        &["config", "set", "k", "v"],
    ] {
        assert_eq!(run(line), None, "no database: {line:?}");
    }
    // An empty file and a database without `_schema_version` are not an authority either.
    std::fs::create_dir_all(dir.path().join("state")).unwrap();
    let db = dir.path().join("state").join("studio.db");
    std::fs::write(&db, b"").unwrap();
    assert_eq!(run(&["status"]), None, "an empty file");
    let conn = rusqlite::Connection::open(&db).unwrap();
    conn.execute("CREATE TABLE other (a)", []).unwrap();
    drop(conn);
    assert_eq!(
        run(&["status"]),
        None,
        "a database without a schema version"
    );
    assert_eq!(run(&["escalation", "list"]), None);
    assert!(!dir.path().join("state").join("files.db").exists());
    // `config show` swallows every failure in Python and prints an empty list: answered.
    assert!(run(&["config", "show"]).is_some());
}

#[test]
fn restore_check_and_backup_plan() {
    check(
        "lifecycle",
        &scenario(vec![
            write("bk-ready/studio.db", "x"),
            write("bk-ready/backup-manifest.json", "{}"),
            write("bk-partial/backup-manifest.json", "{}"),
            ds(&["restore-check", "--backup-path", "{HOME}/bk-ready"]),
            ds(&["restore-check", "--backup-path={HOME}/bk-partial"]),
            ds(&["restore-check", "--backup-path", "{HOME}/not/there/../here"]),
            ds_declines(&["restore-check"]),
            ds_declines(&["restore-check", "--backup-path", ""]),
            ds(&["backup"]),
            ds(&["backup", "--backup-dir", "{HOME}/elsewhere"]),
            ds(&["backup", "--backup-dir={HOME}/x/../y"]),
            // `backup --execute` is not a scenario here: its id and times are the clock's, so a
            // fixture recorded now would be stale the next second. `ds-install/tests/parity.rs`
            // pins the clock; `tests/install_checks/test_ds_rust_routing_install.py` compares the
            // two implementations on one directory.
            ds(&["restore", "{HOME}/bk-ready"]),
            ds(&["restore", "{HOME}/not/there"]),
            ds(&["restore", "--force", "{HOME}/not/there"]),
            ds_declines(&["restore"]),
            ds_declines(&["restore", "{HOME}/bk-ready", "{HOME}/bk-ready"]),
            ds_declines(&["restore", "--exec", "{HOME}/bk-ready"]),
            ds_declines(&["backup", "--backup-dir"]),
            json!({"kind": "ds", "args": ["backup"], "home": false, "declines": true}),
            json!({"kind": "ds", "args": ["restore-check", "--backup-path", "x"], "home": false, "declines": true}),
        ]),
    );
}

/// `declines` for a line whose Python answer writes state: the scenario puts these last.
fn files(args: &[&str]) -> Value {
    let mut line = vec!["files"];
    line.extend_from_slice(args);
    ds(&line)
}

fn files_declined(args: &[&str]) -> Value {
    let mut line = vec!["files"];
    line.extend_from_slice(args);
    ds_declines(&line)
}

#[test]
fn files_commands() {
    let long_name = "n".repeat(45);
    check(
        "files",
        &scenario(vec![
            files(&["list"]),
            files(&["write", "notes", "--content", "hello"]),
            files(&["write", "notes", "--content", "hello again"]),
            files(&[
                "write",
                "notes",
                "--content",
                "scoped",
                "--project-id",
                "p1",
                "--category",
                "handoff",
                "--work-order",
                "WO-1",
            ]),
            files(&[
                "write",
                "\u{fc}n\u{ef}/n\u{f6}te",
                "--content",
                "caf\u{e9} \u{2014} \u{1F600}\nline2",
            ]),
            files(&[
                "write",
                &long_name,
                "--content",
                "long",
                "--category",
                "release",
            ]),
            files(&[
                "write",
                "tagged.v1",
                "--content",
                "x",
                "--content-type",
                "text/x-foo",
            ]),
            files(&["write", "blank", "--content", "", "--allow-empty"]),
            files(&["write", "blank2", "--content", ""]),
            files(&["list"]),
            files(&["list", "--category", "handoff"]),
            files(&["list", "--project-id", "p1"]),
            files(&["list", "--work-order", "WO-1"]),
            files(&["list", "--category", "export"]),
            files(&["list", "--category=handoff", "--project-id=p1"]),
            files(&["read", "notes"]),
            files(&["read", "notes", "--version", "1"]),
            files(&["read", "notes", "--project-id", "p1"]),
            files(&["read", "\u{fc}n\u{ef}/n\u{f6}te"]),
            files(&["read", "blank"]),
            files(&["read", "missing"]),
            files(&["read", "notes", "--version", "9"]),
            files(&["read", "notes", "--project-id", "nobody"]),
            write("plain", "file body\nsecond line\n"),
            write("docs/inner", "inner"),
            write("docs/empty", ""),
            write("data.bin", "no extension rules apply to this"),
            files(&["add", "plain"]),
            files(&[
                "add",
                "plain",
                "--name",
                "x/y",
                "--category",
                "release",
                "--project-id",
                "p1",
            ]),
            files(&[
                "add",
                "docs/inner",
                "--work-order",
                "WO-2",
                "--content-type",
                "text/plain",
            ]),
            files(&["add", "docs/empty"]),
            files(&["add", "{HOME}/plain", "--name", "abs"]),
            files(&["add", "missing"]),
            files(&["add", "docs"]),
            files(&["list", "--work-order", "WO-2"]),
            files(&["read", "plain"]),
            files(&["read", "x/y", "--project-id", "p1"]),
            // Left to Python.
            files_declined(&["write", "from-stdin"]),
            files_declined(&["write", "a.md", "--content", "x"]),
            files_declined(&["add", "data.bin", "--name", "has.dot"]),
            files_declined(&["write", "n", "--content", "-x"]),
            files_declined(&["write", "n", "--content", "a", "--content", "b"]),
            files_declined(&["write", "n", "--contents", "a"]),
            files_declined(&["write", "n", "--content", "a", "--category", "nope"]),
            files_declined(&["list", "--categ", "handoff"]),
            files_declined(&["list", "--category", "nope"]),
            files_declined(&["list", "extra"]),
            files_declined(&["read"]),
            files_declined(&["read", "notes", "--version", "-1"]),
            files_declined(&["read", "notes", "--version", "1_0"]),
            files_declined(&["read", "notes", "--version", "x"]),
            files_declined(&["add"]),
            files_declined(&["add", "plain", "other"]),
            files_declined(&["write", "--content", "x"]),
        ]),
    );
}

/// A files.db whose table predates the category list or the work-order column is rebuilt or
/// altered by Python; the port must leave it untouched and decline.
#[test]
fn a_stale_files_db_is_left_to_python() {
    let h = common::new_home();
    let home = h.home.to_string_lossy().into_owned();
    let db = h.home.join("state").join("files.db");
    let var = |_: &str| None;
    let stdin = Vec::new;
    let ctx = ds_cmds::Ctx {
        var: &var,
        cwd: h.home.clone(),
        now: &ds_cmds::live::now,
        new_id: &ds_cmds::live::new_id,
        stdin: &stdin,
    };
    let list = ["--home", &home, "files", "list"].map(String::from);
    for old in [
        // No work_order_id column.
        "CREATE TABLE ds_files (file_id TEXT NOT NULL PRIMARY KEY, project_id TEXT, category TEXT NOT NULL CHECK (category IN ('handoff','evidence','release','rollback','export','planning')), name TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, content_type TEXT NOT NULL, content BLOB NOT NULL, correlation_id TEXT, created_at TEXT NOT NULL, created_by TEXT, expires_at TEXT, checksum TEXT)",
        // A category list that lacks one.
        "CREATE TABLE ds_files (file_id TEXT NOT NULL PRIMARY KEY, project_id TEXT, work_order_id TEXT, category TEXT NOT NULL CHECK (category IN ('handoff','evidence','release')), name TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, content_type TEXT NOT NULL, content BLOB NOT NULL, correlation_id TEXT, created_at TEXT NOT NULL, created_by TEXT, expires_at TEXT, checksum TEXT)",
    ] {
        let _ = std::fs::remove_file(&db);
        let conn = rusqlite::Connection::open(&db).unwrap();
        conn.execute(old, []).unwrap();
        drop(conn);
        let before = std::fs::read(&db).unwrap();
        assert_eq!(ds_cmds::answer(&list, &ctx), None, "{old}");
        assert_eq!(std::fs::read(&db).unwrap(), before, "the file is untouched");
    }
}
