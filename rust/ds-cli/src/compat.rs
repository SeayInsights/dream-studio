//! `ds-rs ds ...`: the commands of the Python `ds` CLI that `ds-rs` answers byte for byte.
//!
//! `ds-rs` has its own command surface (`db`, `events`, `spool ingest --root --db`, ...) and
//! it does not match the Python `ds`: different flags, and JSON where Python prints text. The
//! `ds` launcher must not change what a command prints, so a command it hands to Rust goes
//! through THIS module instead, which takes the Python invocation (`ds [--home H] spool
//! ingest`), resolves the same locations the Python resolves, and prints what Python prints.
//!
//! The set is [`ROUTES`] and nothing else. A command is added only when its stdout and exit
//! code equal Python's on an isolated home, which `tests/install_checks/test_ds_rust_routing.py`
//! checks by running both. Anything this module does not recognise, or recognises but cannot
//! answer identically in the situation it finds, returns [`NOT_ROUTED`] before it has read
//! standard input, written a file or printed a byte, and the launcher then runs Python.
//!
//! Where Python's answer depends on something only Python can see, the answer is "not routed",
//! never a guess:
//!
//! * no `--home` and no `DREAM_STUDIO_HOME` (an installed app defaults to the home recorded in
//!   its own venv, which only Python can read), or a home spelled with `~`;
//! * the authority is missing or holds no schema: Python's `assert_may_create_database`
//!   decides whether that may be created (it refuses in an installed home that lost its
//!   authority), and the port does not carry that guard.

mod evals;
mod grader;
mod mcp;
mod pulse;
mod pyout;
mod verified;

use std::path::{Path, PathBuf};

use rusqlite::{Connection, OpenFlags};

/// Exit code for "this invocation is not one `ds-rs ds` answers; run Python". Chosen so that
/// it is never a code a routed command returns (those are 0 and 1) and is not clap's usage
/// error (2) or a panic (101).
pub const NOT_ROUTED: u8 = 78;

/// The Python command paths answered here. The launcher keeps its own list (`ROUTED` in
/// `interfaces/cli/ds_route.py`); a test fails when the two differ.
///
/// A word spelled `<name>` stands for any one word of the invocation (a projection's name); the
/// others must match exactly. `interfaces/cli/ds_route.py` reads the same convention.
pub const ROUTES: &[&[&str]] = &[
    &["spool", "ingest"],
    &["projection", "list"],
    &["projection", "status", "<name>"],
    // The commands that need neither a flag nor a positional (the router carries only `--home`).
    &["pulse"],
    &["grader", "profiles"],
    &["eval", "baseline"],
    &["mcp", "token"],
    &["mcp", "client", "list"],
    &["verified-run", "capabilities"],
];

/// The route prefixes answered with their own arguments (`work-order start ID --in-sequence`):
/// `compat_work_order.rs` reads those, and `ds_route.ROUTED_WITH_ARGUMENTS` lists the same.
pub use crate::compat_work_order::VERB_ROUTES;

/// The same environment, as `ds-queries` (parser, home and migration gate shared by every routed
/// command) takes it.
pub fn queries_env<'a>(env: &Env<'a>) -> ds_queries::Env<'a> {
    ds_queries::Env {
        var: env.var,
        cwd: env.cwd.clone(),
    }
}

/// Every command answered here: [`ROUTES`], the query commands of `ds-queries`, the
/// `ds work-order` commands of `compat_wo` and the authority doors of `compat_doors.rs`.
pub fn all_routes() -> Vec<Vec<&'static str>> {
    ROUTES
        .iter()
        .chain(ds_queries::ROUTES)
        .chain(crate::compat_wo::ROUTES)
        .copied()
        .map(|r| r.to_vec())
        .chain(crate::compat_doors::routes())
        .collect()
}

/// Does the invocation's words match a route (`<name>` matching any one word)?
fn matches(route: &[&str], words: &[&str]) -> bool {
    route.len() == words.len()
        && route
            .iter()
            .zip(words)
            .all(|(r, w)| (r.starts_with('<') && r.ends_with('>')) || r == w)
}

/// What a routed command produced: its stdout and stderr text and its exit code.
#[derive(Debug, PartialEq, Eq)]
pub struct Outcome {
    pub stdout: String,
    pub stderr: String,
    pub code: u8,
}

/// The process environment and working directory, as arguments so tests need not set them.
pub struct Env<'a> {
    pub var: &'a dyn Fn(&str) -> Option<String>,
    pub cwd: PathBuf,
}

/// Python's `print` ends a line with `\r\n` on Windows (text mode), `\n` elsewhere.
const NEWLINE: &str = if cfg!(windows) { "\r\n" } else { "\n" };

/// Text as Python's text-mode standard streams write it: every `\n` is the platform's newline.
pub(crate) fn text_mode(text: &str) -> String {
    text.replace('\n', NEWLINE)
}

/// An environment variable as Python's `if os.environ.get(name):` sees it: empty is unset.
fn set(env: &Env, name: &str) -> Option<String> {
    (env.var)(name).filter(|v| !v.is_empty())
}

/// `--home` and the command words, or `None` when the invocation uses anything else (another
/// flag, an extra word, a repeated `--home`): argparse accepts abbreviations and orders this
/// does not, so the strict reading is "exactly the shapes listed in the module docs".
fn parse(args: &[String]) -> Option<(Option<String>, Vec<&str>)> {
    let mut home = None;
    let mut words = Vec::new();
    let mut it = args.iter();
    while let Some(arg) = it.next() {
        if arg == "--home" {
            if home.is_some() {
                return None;
            }
            home = Some(it.next()?.clone());
        } else if let Some(value) = arg.strip_prefix("--home=") {
            if home.is_some() {
                return None;
            }
            home = Some(value.to_string());
        } else if arg.starts_with('-') {
            return None;
        } else {
            words.push(arg.as_str());
        }
    }
    Some((home, words))
}

fn absolute(path: &str, cwd: &Path) -> PathBuf {
    let p = Path::new(path);
    if p.is_absolute() {
        p.to_path_buf()
    } else {
        cwd.join(p)
    }
}

/// Where Python's `spool ingest` reads and writes: the spool root and the authority file.
/// `--home` wins over the environment (`_home_environment` overwrites it); otherwise each
/// variable names its own location, and the home is needed only for one that is unset.
fn locations(home: Option<&str>, env: &Env) -> Option<(PathBuf, PathBuf)> {
    if let Some(h) = home {
        if h.is_empty() {
            return None; // Python: `Path(args.home) if args.home else None`
        }
        let home = absolute(h, &env.cwd);
        return Some((home.join("events"), home.join("state").join("studio.db")));
    }
    let spool = set(env, "DS_SPOOL_ROOT").map(|p| absolute(&p, &env.cwd));
    let db = set(env, "DREAM_STUDIO_DB_PATH").map(|p| absolute(&p, &env.cwd));
    if let (Some(spool), Some(db)) = (&spool, &db) {
        return Some((spool.clone(), db.clone()));
    }
    let home = set(env, "DREAM_STUDIO_HOME")?;
    if home.starts_with('~') {
        return None; // Python expands it; this does not
    }
    let home = absolute(&home, &env.cwd);
    Some((
        spool.unwrap_or_else(|| home.join("events")),
        db.unwrap_or_else(|| home.join("state").join("studio.db")),
    ))
}

/// True when the file is a database the migrations ran on (it has `_schema_version`), which
/// is the one case Python's creation guard cannot refuse.
pub(crate) fn has_authority_schema(db: &Path) -> bool {
    let Ok(meta) = std::fs::metadata(db) else {
        return false;
    };
    if !meta.is_file() || meta.len() == 0 {
        return false;
    }
    let Ok(conn) = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY) else {
        return false;
    };
    conn.query_row(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = '_schema_version'",
        [],
        |_| Ok(()),
    )
    .is_ok()
}

/// `ds spool ingest`: Python's `cmd_ingest`.
fn spool_ingest(root: &Path, db: &Path) -> Outcome {
    match ds_spool::ingest_pending(root, db) {
        Ok(r) if r.processed == 0 && r.failed == 0 => Outcome {
            stdout: format!("no events to ingest{NEWLINE}"),
            stderr: String::new(),
            code: 0,
        },
        Ok(r) => Outcome {
            stdout: format!(
                "ingested: processed={} failed={} skipped={}{NEWLINE}",
                r.processed, r.failed, r.skipped
            ),
            stderr: String::new(),
            code: 0,
        },
        // Python raises here (a traceback, exit 1, nothing on stdout).
        Err(_) => Outcome {
            stdout: String::new(),
            stderr: String::new(),
            code: 1,
        },
    }
}

// ---- `ds projection list` and `ds projection status NAME` --------------------------------------
//
// Python's `_cmd_list` and `_cmd_status` (`interfaces/cli/projection_cli.py`) read `projection_state`
// through a read-only connection and print. But once they have a row to show they build the
// projection engine (`_get_engine`), and that is not a read: `DatabaseRuntime` sets WAL mode and
// runs the pending migrations, and registering the six projections inserts their
// `projection_state` rows. A Rust answer would have to reproduce all of that to leave the same
// authority behind, and cannot know whether the migrations Python would run are pending, so Rust
// answers only the two paths on which Python never reaches the engine:
//
// * `list` over an empty `projection_state`: `No projections registered.`, exit 0;
// * `status NAME` where `projection_state` has no such row: nothing on stdout, a sentence on
//   stderr, exit 1.
//
// Everything else (a row to show, an error reading the table, no database file) is Python's.

/// The authority file `ds projection ...` reads: `--home` wins, then `DREAM_STUDIO_DB_PATH`, then
/// `DREAM_STUDIO_HOME` (`core.config.database._default_db_path`). The home recorded in an
/// installed app's venv, and a `~`, are Python's to resolve.
fn db_location(home: Option<&str>, env: &Env) -> Option<PathBuf> {
    if let Some(h) = home {
        if h.is_empty() {
            return None; // Python: `Path(args.home) if args.home else None`
        }
        return Some(absolute(h, &env.cwd).join("state").join("studio.db"));
    }
    if let Some(db) = set(env, "DREAM_STUDIO_DB_PATH") {
        return Some(absolute(&db, &env.cwd));
    }
    let home = set(env, "DREAM_STUDIO_HOME")?;
    if home.starts_with('~') {
        return None;
    }
    Some(absolute(&home, &env.cwd).join("state").join("studio.db"))
}

/// The columns and order Python's `list` selects, so a table that lacks one fails here as there.
const LIST_SQL: &str = "SELECT projection_name, last_processed_business_event_id, \
    last_processed_ai_event_id, events_processed_total, events_failed_total, last_run_at \
    FROM projection_state ORDER BY projection_name";

/// The columns Python's `status` selects.
const STATUS_SQL: &str = "SELECT projection_name, last_processed_business_event_id, \
    last_processed_ai_event_id, last_run_at, events_processed_total, events_failed_total \
    FROM projection_state WHERE projection_name = ?";

/// A read-only connection, as Python's `get_connection(read_only=True)`: the file must exist.
fn open_read_only(db: &Path) -> Option<Connection> {
    if !std::fs::metadata(db).ok()?.is_file() {
        return None;
    }
    Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).ok()
}

fn projection_list(db: &Path) -> Option<Outcome> {
    let conn = open_read_only(db)?;
    let mut stmt = conn.prepare(LIST_SQL).ok()?;
    let mut rows = stmt.query([]).ok()?;
    if rows.next().ok()?.is_some() {
        return None; // a table to print, then the engine: Python's
    }
    Some(Outcome {
        stdout: format!("No projections registered.{NEWLINE}"),
        stderr: String::new(),
        code: 0,
    })
}

fn projection_status(db: &Path, name: &str) -> Option<Outcome> {
    // Python interpolates the name into a sentence on stderr; its encoding is Python's to judge.
    if !name.bytes().all(|b| (0x20..0x7f).contains(&b)) {
        return None;
    }
    let conn = open_read_only(db)?;
    let mut stmt = conn.prepare(STATUS_SQL).ok()?;
    let mut rows = stmt.query([name]).ok()?;
    if rows.next().ok()?.is_some() {
        return None; // a status to print, then the engine: Python's
    }
    Some(Outcome {
        stdout: String::new(),
        stderr: format!("Projection '{name}' not found in projection_state.{NEWLINE}"),
        code: 1,
    })
}

/// Answer one `ds` invocation (the arguments after the program name), or `None` when it is
/// not one this module answers identically.
pub fn run(args: &[String], env: &Env) -> Option<Outcome> {
    if crate::compat_work_order::claims(args) {
        return crate::compat_work_order::run(args, env);
    }
    if let Some(claimed) = crate::compat_doors::run(args, env) {
        return claimed;
    }
    // The `ds work-order` commands: their own argument contract and gates.
    if let Some(out) = crate::compat_wo::run(args, env) {
        return Some(out);
    }
    // The read-only query commands (`ds-queries`): their own argument contract and gates.
    if let Some(out) = ds_queries::run(args, &queries_env(env)) {
        return Some(Outcome {
            stdout: out.stdout,
            stderr: String::new(),
            code: out.code,
        });
    }
    let (home, words) = parse(args)?;
    if !ROUTES.iter().any(|route| matches(route, &words)) {
        return None;
    }
    match words[..] {
        ["spool", "ingest"] => {
            let (root, db) = locations(home.as_deref(), env)?;
            if !has_authority_schema(&db) {
                return None;
            }
            Some(spool_ingest(&root, &db))
        }
        ["projection", "list"] => projection_list(&db_location(home.as_deref(), env)?),
        ["projection", "status", name] => {
            projection_status(&db_location(home.as_deref(), env)?, name)
        }
        ["pulse"] => pulse::run(home.as_deref(), env),
        ["grader", "profiles"] => grader::run(env),
        ["eval", "baseline"] => evals::baseline(home.as_deref(), env),
        ["mcp", "token"] => mcp::token(home.as_deref(), env),
        ["mcp", "client", "list"] => mcp::client_list(home.as_deref(), env),
        ["verified-run", "capabilities"] => Some(verified::capabilities()),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| s.to_string()).collect()
    }

    fn locate(list: &[&str], vars: &[(&'static str, &str)]) -> Option<(PathBuf, PathBuf)> {
        let map: std::collections::HashMap<_, _> =
            vars.iter().map(|(k, v)| (*k, v.to_string())).collect();
        let var = |name: &str| map.get(name).cloned();
        let env = Env {
            var: &var,
            cwd: PathBuf::from("/w"),
        };
        let (home, _words) = parse(&args(list))?;
        locations(home.as_deref(), &env)
    }

    #[test]
    fn only_the_exact_shapes_parse() {
        assert!(parse(&args(&["--home", "H", "spool", "ingest"])).is_some());
        assert!(parse(&args(&["--home=H", "spool", "ingest"])).is_some());
        // Another flag, a repeated --home, a dangling --home: argparse would take them,
        // this does not, so Python answers.
        assert!(parse(&args(&["--debug", "spool", "ingest"])).is_none());
        assert!(parse(&args(&["--home", "A", "--home", "B", "spool"])).is_none());
        assert!(parse(&args(&["spool", "ingest", "--home"])).is_none());
        assert!(parse(&args(&["spool", "ingest", "-h"])).is_none());
    }

    #[test]
    fn only_listed_commands_are_answered() {
        let var = |_: &str| None;
        let env = Env {
            var: &var,
            cwd: PathBuf::from("/w"),
        };
        for unlisted in [
            &["spool", "archive"][..],
            &["spool", "ingest", "extra"],
            &["spool"],
            &["projection", "list", "extra"],
            &["projection", "status"],
            &["projection", "status", "a", "b"],
            &["projection", "rebuild", "x"],
            &["projection", "dead-letter", "list"],
            &["analyze", "aggregate"],
            &["doctor"],
            &[],
        ] {
            assert_eq!(run(&args(unlisted), &env), None, "{unlisted:?}");
        }
    }

    #[test]
    fn home_flag_names_both_locations_and_beats_the_environment() {
        let (root, db) = locate(
            &["--home", "/h", "spool", "ingest"],
            &[
                ("DS_SPOOL_ROOT", "/elsewhere"),
                ("DREAM_STUDIO_DB_PATH", "/x.db"),
            ],
        )
        .unwrap();
        assert_eq!(root, Path::new("/h/events"));
        assert_eq!(db, Path::new("/h/state/studio.db"));
    }

    #[test]
    fn without_a_home_each_variable_names_its_own_location() {
        let both = [("DS_SPOOL_ROOT", "/s"), ("DREAM_STUDIO_DB_PATH", "/d.db")];
        let (root, db) = locate(&["spool", "ingest"], &both).unwrap();
        assert_eq!((root, db), (PathBuf::from("/s"), PathBuf::from("/d.db")));
        // One unset: the home fills it in; with no home either, Python's answer is needed.
        assert_eq!(
            locate(&["spool", "ingest"], &[("DS_SPOOL_ROOT", "/s")]),
            None
        );
        let (root, db) = locate(
            &["spool", "ingest"],
            &[("DS_SPOOL_ROOT", "/s"), ("DREAM_STUDIO_HOME", "/h")],
        )
        .unwrap();
        assert_eq!(
            (root, db),
            (PathBuf::from("/s"), PathBuf::from("/h/state/studio.db"))
        );
        assert_eq!(locate(&["spool", "ingest"], &[]), None);
        // An empty variable is unset, as in Python.
        assert_eq!(
            locate(&["spool", "ingest"], &[("DREAM_STUDIO_HOME", "")]),
            None
        );
        // A tilde is expanded by Python only.
        assert_eq!(
            locate(&["spool", "ingest"], &[("DREAM_STUDIO_HOME", "~/x")]),
            None
        );
    }

    #[test]
    fn a_relative_home_is_taken_from_the_working_directory() {
        let (root, _) = locate(&["--home", "rel", "spool", "ingest"], &[]).unwrap();
        assert_eq!(root, Path::new("/w/rel/events"));
    }

    #[test]
    fn a_missing_or_schemaless_authority_is_left_to_python() {
        let dir = tempfile::tempdir().unwrap();
        let home = dir.path().to_str().unwrap().to_string();
        let var = |_: &str| None;
        let env = Env {
            var: &var,
            cwd: dir.path().to_path_buf(),
        };
        let invoke = || run(&args(&["--home", &home, "spool", "ingest"]), &env);
        assert_eq!(invoke(), None, "no database");
        std::fs::create_dir_all(dir.path().join("state")).unwrap();
        let db = dir.path().join("state").join("studio.db");
        std::fs::write(&db, b"").unwrap();
        assert_eq!(invoke(), None, "an empty file");
        let conn = Connection::open(&db).unwrap();
        conn.execute("CREATE TABLE other (a)", []).unwrap();
        drop(conn);
        assert_eq!(invoke(), None, "a database without _schema_version");
    }

    #[test]
    fn an_empty_inbox_prints_what_python_prints() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("state")).unwrap();
        let conn = Connection::open(dir.path().join("state").join("studio.db")).unwrap();
        conn.execute("CREATE TABLE _schema_version (version INTEGER)", [])
            .unwrap();
        drop(conn);
        let home = dir.path().to_str().unwrap().to_string();
        let var = |_: &str| None;
        let env = Env {
            var: &var,
            cwd: dir.path().to_path_buf(),
        };
        let out = run(&args(&["--home", &home, "spool", "ingest"]), &env).unwrap();
        assert_eq!(out.stdout, format!("no events to ingest{NEWLINE}"));
        assert_eq!(out.code, 0);
    }

    fn state_home(rows: &[&str]) -> (tempfile::TempDir, String) {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("state")).unwrap();
        let conn = Connection::open(dir.path().join("state").join("studio.db")).unwrap();
        conn.execute_batch(
            "CREATE TABLE projection_state (projection_name TEXT PRIMARY KEY,
               last_processed_business_event_id TEXT, last_processed_ai_event_id TEXT,
               last_run_at TEXT, events_processed_total INTEGER DEFAULT 0,
               events_failed_total INTEGER DEFAULT 0)",
        )
        .unwrap();
        for name in rows {
            conn.execute(
                "INSERT INTO projection_state (projection_name) VALUES (?)",
                [name],
            )
            .unwrap();
        }
        drop(conn);
        let home = dir.path().to_str().unwrap().to_string();
        (dir, home)
    }

    fn invoke(home: &str, words: &[&str]) -> Option<Outcome> {
        let var = |_: &str| None;
        let env = Env {
            var: &var,
            cwd: PathBuf::from("/nowhere"),
        };
        let mut list = vec!["--home", home];
        list.extend_from_slice(words);
        run(&args(&list), &env)
    }

    #[test]
    fn an_empty_projection_list_says_so() {
        let (_dir, home) = state_home(&[]);
        let out = invoke(&home, &["projection", "list"]).unwrap();
        assert_eq!(out.stdout, format!("No projections registered.{NEWLINE}"));
        assert_eq!((out.stderr.as_str(), out.code), ("", 0));
    }

    #[test]
    fn a_list_with_rows_is_left_to_python_because_it_then_builds_the_engine() {
        let (_dir, home) = state_home(&["work_order_projection"]);
        assert_eq!(invoke(&home, &["projection", "list"]), None);
    }

    #[test]
    fn an_unknown_projection_is_refused_as_python_refuses_it() {
        let (_dir, home) = state_home(&["work_order_projection"]);
        let out = invoke(&home, &["projection", "status", "nope"]).unwrap();
        assert_eq!(out.stdout, "");
        assert_eq!(
            out.stderr,
            format!("Projection 'nope' not found in projection_state.{NEWLINE}")
        );
        assert_eq!(out.code, 1);
        // The name is bound, not interpolated into SQL.
        let out = invoke(&home, &["projection", "status", "x' OR '1'='1"]).unwrap();
        assert_eq!(out.code, 1);
        // A known one is Python's.
        assert_eq!(
            invoke(&home, &["projection", "status", "work_order_projection"]),
            None
        );
    }

    #[test]
    fn a_name_python_might_not_print_is_left_to_it() {
        let (_dir, home) = state_home(&[]);
        for name in ["caf\u{e9}", "tab\there", "nul\u{0}"] {
            assert_eq!(
                invoke(&home, &["projection", "status", name]),
                None,
                "{name:?}"
            );
        }
    }

    #[test]
    fn no_database_or_no_table_is_left_to_python() {
        let dir = tempfile::tempdir().unwrap();
        let home = dir.path().to_str().unwrap().to_string();
        assert_eq!(invoke(&home, &["projection", "list"]), None, "no file");
        std::fs::create_dir_all(dir.path().join("state")).unwrap();
        let db = dir.path().join("state").join("studio.db");
        std::fs::write(&db, b"").unwrap();
        assert_eq!(
            invoke(&home, &["projection", "list"]),
            None,
            "an empty file"
        );
        Connection::open(&db)
            .unwrap()
            .execute("CREATE TABLE other (a)", [])
            .unwrap();
        assert_eq!(invoke(&home, &["projection", "list"]), None, "no table");
        assert_eq!(
            invoke(&home, &["projection", "status", "x"]),
            None,
            "no table"
        );
    }

    #[test]
    fn the_database_is_found_as_python_finds_it() {
        let var = |name: &str| match name {
            "DREAM_STUDIO_DB_PATH" => Some("rel.db".to_string()),
            "DREAM_STUDIO_HOME" => Some("/h".to_string()),
            _ => None,
        };
        let env = Env {
            var: &var,
            cwd: PathBuf::from("/w"),
        };
        assert_eq!(db_location(None, &env), Some(PathBuf::from("/w/rel.db")));
        assert_eq!(
            db_location(Some("/x"), &env),
            Some(PathBuf::from("/x/state/studio.db"))
        );
        assert_eq!(db_location(Some(""), &env), None);
        let var = |name: &str| (name == "DREAM_STUDIO_HOME").then(|| "~/h".to_string());
        let env = Env {
            var: &var,
            cwd: PathBuf::from("/w"),
        };
        assert_eq!(db_location(None, &env), None);
        let var = |_: &str| None;
        let env = Env {
            var: &var,
            cwd: PathBuf::from("/w"),
        };
        assert_eq!(db_location(None, &env), None);
    }

    #[test]
    fn a_name_placeholder_matches_exactly_one_word() {
        let route = ["projection", "status", "<name>"];
        assert!(matches(&route, &["projection", "status", "x"]));
        assert!(matches(&route, &["projection", "status", ""]));
        assert!(!matches(&route, &["projection", "status"]));
        assert!(!matches(&route, &["projection", "status", "a", "b"]));
        assert!(!matches(&route, &["projection", "list", "x"]));
    }
}
