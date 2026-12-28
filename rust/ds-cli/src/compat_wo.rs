//! The `ds work-order` commands that change the authority and print a document with no id or
//! timestamp in it, answered by `ds-rs ds ...` as the Python CLI answers them.
//!
//! The doors are `ds-doors` (`status`, `ordering`); this module is the part `compat.rs` owns
//! for every routed command: the exact argument contract ([`crate::wo_args`]), where the
//! authority and the spool are, whether Python's own open of the authority would be a plain
//! open of the same schema, and how the document is printed. Anywhere Rust cannot answer what
//! Python would, [`run`] returns `None` BEFORE it has read or written anything, and `ds` runs
//! Python.
//!
//! Python's write commands open the authority with `_connect`, which sets WAL, and runs
//! `run_migrations`: a pending migration is applied (a released one) or skipped with a warning
//! on standard error (an unreleased one), and a database newer than the code raises. A routed
//! write therefore proceeds only on an authority already at the newest shipped migration
//! ([`gate_open`]): otherwise Rust would write into a schema Python had just changed, or stay
//! silent where Python warns.
//!
//! The home is resolved as `ds` does: `--home` beats everything, else `DREAM_STUDIO_HOME`.
//! With neither (an installed app defaults to the home recorded in its own venv, which only
//! Python can read), with a home spelled with `~`, or with `DREAM_STUDIO_DB_PATH` naming a
//! different file than `<home>/state/studio.db`, the answer is Python's. The spool is
//! `<home>/events`, or `DS_SPOOL_ROOT` when no `--home` was given and it is set.

use std::path::{Path, PathBuf};
use std::time::Duration;

use ds_doors::{ordering, status};
use rusqlite::{Connection, OpenFlags};
use serde_json::Value;

use crate::compat::{Env, Outcome};
use crate::wo_args::{parse, Operand, Opt, Parsed, Shape};

include!(concat!(env!("OUT_DIR"), "/migrations.rs"));

const NEWLINE: &str = if cfg!(windows) { "\r\n" } else { "\n" };

const NOTE: Opt = Opt {
    name: "note",
    flag: "--note",
    value: true,
    required: false,
    choices: None,
};

const BLOCK: Shape = Shape {
    words: &["work-order", "block"],
    operands: &[Operand::Text],
    options: &[Opt {
        name: "reason",
        flag: "--reason",
        value: true,
        required: true,
        choices: None,
    }],
};
const UNBLOCK: Shape = Shape {
    words: &["work-order", "unblock"],
    operands: &[Operand::Text],
    options: &[],
};
const REVIEW: Shape = Shape {
    words: &["work-order", "review"],
    operands: &[Operand::Text],
    options: &[NOTE],
};
const PUSHED: Shape = Shape {
    words: &["work-order", "pushed"],
    operands: &[Operand::Text],
    options: &[NOTE],
};
const CI_FAILED: Shape = Shape {
    words: &["work-order", "ci-failed"],
    operands: &[Operand::Text],
    options: &[NOTE],
};
const SET_ORDER: Shape = Shape {
    words: &["work-order", "set-order"],
    operands: &[Operand::Text, Operand::Int],
    options: &[],
};
const ADD_DEP: Shape = Shape {
    words: &["work-order", "add-dep"],
    operands: &[Operand::Text, Operand::Text],
    options: &[],
};
const REMOVE_DEP: Shape = Shape {
    words: &["work-order", "remove-dep"],
    operands: &[Operand::Text, Operand::Text],
    options: &[],
};

/// Every command answered here, as the router names them.
pub const ROUTES: &[&[&str]] = &[
    &["work-order", "block"],
    &["work-order", "unblock"],
    &["work-order", "review"],
    &["work-order", "pushed"],
    &["work-order", "ci-failed"],
    &["work-order", "set-order"],
    &["work-order", "add-dep"],
    &["work-order", "remove-dep"],
];

#[derive(Clone, Copy)]
enum Command {
    Block,
    Unblock,
    Review,
    Pushed,
    CiFailed,
    SetOrder,
    AddDep,
    RemoveDep,
}

fn absolute(path: &str, cwd: &Path) -> PathBuf {
    let p = Path::new(path);
    if p.is_absolute() {
        p.to_path_buf()
    } else {
        cwd.join(p)
    }
}

/// An environment variable as Python's `if os.environ.get(name):` sees it: empty is unset.
fn set(env: &Env, name: &str) -> Option<String> {
    (env.var)(name).filter(|v| !v.is_empty())
}

/// The authority file and the spool root a command uses, or `None` when only Python can say.
fn locate(home_arg: Option<&str>, env: &Env) -> Option<(PathBuf, PathBuf)> {
    let (home, spool) = match home_arg {
        // `Path(args.home) if args.home else None`: an empty --home is no --home.
        Some("") => return None,
        Some(h) => {
            let home = absolute(h, &env.cwd);
            let spool = home.join("events");
            (home, spool)
        }
        None => {
            let h = set(env, "DREAM_STUDIO_HOME")?;
            if h.starts_with('~') {
                return None; // Python expands it; this does not
            }
            let home = absolute(&h, &env.cwd);
            if let Some(db) = set(env, "DREAM_STUDIO_DB_PATH") {
                if absolute(&db, &env.cwd) != home.join("state").join("studio.db") {
                    return None; // another file is "the default authority" for the lost-home check
                }
            }
            let spool = match set(env, "DS_SPOOL_ROOT") {
                Some(s) => absolute(&s, &env.cwd),
                None => home.join("events"),
            };
            (home, spool)
        }
    };
    Some((home.join("state").join("studio.db"), spool))
}

/// `applied_schema_version`: `MAX(version)`, 0 when there is none; `None` when there is no
/// `_schema_version` table.
fn applied_version(conn: &Connection) -> Option<i64> {
    conn.query_row("SELECT MAX(version) FROM _schema_version", [], |r| {
        r.get::<_, Option<i64>>(0)
    })
    .ok()
    .map(|v| v.unwrap_or(0))
}

/// Is the authority a database Python's `_connect` would open without changing it or saying
/// anything? `run_migrations` APPLIES a pending released migration, SKIPS an unreleased one
/// with a `RuntimeWarning` on standard error (which names Python's own source file and line,
/// so Rust could not print it identically), and raises on a database newer than the code. The
/// one database it leaves alone in silence is one already at the newest shipped migration, so
/// that is the only one answered here. A missing file, an empty one and one with no
/// `_schema_version` are Python's to judge too. Read-only: it writes nothing.
fn gate_open(db: &Path) -> bool {
    let Ok(conn) = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY) else {
        return false;
    };
    if conn.busy_timeout(Duration::from_secs(30)).is_err() {
        return false;
    }
    LATEST_MIGRATION > 0 && applied_version(&conn) == Some(LATEST_MIGRATION)
}

fn command_of(args: &[String]) -> Option<(Command, Parsed)> {
    for (shape, command) in [
        (&BLOCK, Command::Block),
        (&UNBLOCK, Command::Unblock),
        (&REVIEW, Command::Review),
        (&PUSHED, Command::Pushed),
        (&CI_FAILED, Command::CiFailed),
        (&SET_ORDER, Command::SetOrder),
        (&ADD_DEP, Command::AddDep),
        (&REMOVE_DEP, Command::RemoveDep),
    ] {
        if let Some(parsed) = parse(args, shape) {
            return Some((command, parsed));
        }
    }
    None
}

/// `print(json.dumps(result, indent=2)); return 0 if result.get("ok") else 1`.
fn answer(doc: &Value) -> Outcome {
    Outcome {
        stdout: format!("{}{NEWLINE}", ds_doors::render(doc).replace('\n', NEWLINE)),
        code: u8::from(!ds_doors::is_ok(doc)),
    }
}

/// Answer one `ds` invocation, or `None` when it is not one this module answers identically.
pub fn run(args: &[String], env: &Env) -> Option<Outcome> {
    let (command, parsed) = command_of(args)?;
    let (db, spool) = locate(parsed.home.as_deref(), env)?;
    if !gate_open(&db) {
        return None;
    }
    let door_env = ds_doors::Env::live(db, spool);
    let id = parsed.operands.first().map(String::as_str).unwrap_or("");
    // A door that fails (`Err`) has written nothing Python would not: Python raises there too,
    // and Python answers.
    let doc = match command {
        Command::Block => {
            status::block_work_order(&door_env, id, parsed.value("reason").unwrap_or(""))
        }
        Command::Unblock => status::unblock_work_order(&door_env, id),
        Command::Review => {
            status::advance_work_order(&door_env, id, "in_review", parsed.value("note"))
        }
        Command::Pushed => {
            status::advance_work_order(&door_env, id, "pushed", parsed.value("note"))
        }
        Command::CiFailed => {
            status::advance_work_order(&door_env, id, "ci_issues", parsed.value("note"))
        }
        Command::SetOrder => ordering::set_sequence_order(&door_env, id, parsed.int(1)),
        Command::AddDep => ordering::add_dependency(&door_env, id, &parsed.operands[1]),
        Command::RemoveDep => ordering::remove_dependency(&door_env, id, &parsed.operands[1]),
    };
    doc.ok().map(|doc| answer(&doc))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| s.to_string()).collect()
    }

    fn env_with<'a>(var: &'a dyn Fn(&str) -> Option<String>) -> Env<'a> {
        Env {
            var,
            cwd: PathBuf::from("/w"),
        }
    }

    #[test]
    fn every_route_has_a_shape_and_every_shape_a_route() {
        let shapes = [
            &BLOCK,
            &UNBLOCK,
            &REVIEW,
            &PUSHED,
            &CI_FAILED,
            &SET_ORDER,
            &ADD_DEP,
            &REMOVE_DEP,
        ];
        let words: Vec<&[&str]> = shapes.iter().map(|s| s.words).collect();
        assert_eq!(words, ROUTES.to_vec());
    }

    #[test]
    fn the_home_flag_names_the_authority_and_beats_the_environment() {
        let var = |n: &str| match n {
            "DREAM_STUDIO_HOME" => Some("/other".to_string()),
            "DS_SPOOL_ROOT" => Some("/elsewhere".to_string()),
            _ => None,
        };
        let env = env_with(&var);
        let (db, spool) = locate(Some("/h"), &env).unwrap();
        assert_eq!(db, Path::new("/h/state/studio.db"));
        assert_eq!(spool, Path::new("/h/events"));
        assert_eq!(
            locate(Some("rel"), &env).unwrap().0,
            Path::new("/w/rel/state/studio.db")
        );
        assert_eq!(locate(Some(""), &env), None);
    }

    #[test]
    fn without_the_flag_only_an_unambiguous_environment_answers() {
        let none = |_: &str| None;
        assert_eq!(locate(None, &env_with(&none)), None);
        let tilde = |n: &str| (n == "DREAM_STUDIO_HOME").then(|| "~/x".to_string());
        assert_eq!(locate(None, &env_with(&tilde)), None);
        let empty = |n: &str| (n == "DREAM_STUDIO_HOME").then(String::new);
        assert_eq!(locate(None, &env_with(&empty)), None);
        let home = |n: &str| (n == "DREAM_STUDIO_HOME").then(|| "/h".to_string());
        let (db, spool) = locate(None, &env_with(&home)).unwrap();
        assert_eq!(
            (db, spool),
            (
                PathBuf::from("/h/state/studio.db"),
                PathBuf::from("/h/events")
            )
        );
        let spooled = |n: &str| match n {
            "DREAM_STUDIO_HOME" => Some("/h".to_string()),
            "DS_SPOOL_ROOT" => Some("/s".to_string()),
            _ => None,
        };
        assert_eq!(
            locate(None, &env_with(&spooled)).unwrap().1,
            Path::new("/s")
        );
        // A different DREAM_STUDIO_DB_PATH makes another file "the default authority".
        let split = |n: &str| match n {
            "DREAM_STUDIO_HOME" => Some("/h".to_string()),
            "DREAM_STUDIO_DB_PATH" => Some("/elsewhere.db".to_string()),
            _ => None,
        };
        assert_eq!(locate(None, &env_with(&split)), None);
    }

    fn database_at(dir: &Path, versions: &[i64]) -> PathBuf {
        let db = dir.join("studio.db");
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "CREATE TABLE _schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)",
        )
        .unwrap();
        for v in versions {
            conn.execute("INSERT INTO _schema_version VALUES (?1, 'x')", [v])
                .unwrap();
        }
        db
    }

    #[test]
    fn the_build_knows_the_newest_shipped_migration() {
        assert!(
            LATEST_MIGRATION > 0,
            "no migrations were recorded at build time"
        );
    }

    #[test]
    fn the_authority_is_opened_only_at_the_newest_shipped_migration() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("studio.db");
        assert!(!gate_open(&db), "no file");
        std::fs::write(&db, b"").unwrap();
        assert!(!gate_open(&db), "an empty file");
        std::fs::write(&db, b"this is not a database at all, just text").unwrap();
        assert!(!gate_open(&db), "not a database");
        std::fs::remove_file(&db).unwrap();
        let conn = Connection::open(&db).unwrap();
        conn.execute("CREATE TABLE other (a)", []).unwrap();
        drop(conn);
        assert!(!gate_open(&db), "no _schema_version");
        for (versions, opened, why) in [
            (vec![LATEST_MIGRATION], true, "at the newest"),
            (
                vec![1, LATEST_MIGRATION],
                true,
                "at the newest, older ones recorded too",
            ),
            (
                vec![LATEST_MIGRATION - 1],
                false,
                "one behind: Python applies or warns",
            ),
            (vec![], false, "nothing applied: Python migrates"),
            (
                vec![LATEST_MIGRATION + 1],
                false,
                "newer than the code: Python raises",
            ),
        ] {
            std::fs::remove_file(&db).unwrap();
            let db = database_at(dir.path(), &versions);
            assert_eq!(gate_open(&db), opened, "{why}");
        }
    }

    #[test]
    fn a_line_no_shape_takes_is_declined_before_the_authority_is_looked_at() {
        let none = |_: &str| None;
        let env = env_with(&none);
        for line in [
            &["work-order", "block", "w", "--reason", "x"][..], // no home at all
            &["--home", "/h", "work-order", "block", "w"],      // --reason is required
            &["--home", "/h", "work-order", "block", "w", "--rea", "x"],
            &["--home", "/h", "work-order", "set-order", "w", "-5"],
            &["--home", "/h", "work-order", "start", "w"],
        ] {
            assert_eq!(run(&args(line), &env), None, "{line:?}");
        }
    }
}
