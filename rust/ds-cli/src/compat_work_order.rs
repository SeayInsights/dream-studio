//! `ds-rs ds [--home H] work-order <verb> ...`: the lifecycle doors that answer as Python does.
//!
//! The doors themselves live in `ds-doors` (parity-tested against Python's `core/work_orders`);
//! this module is the part that makes them a `ds` command: the argument contract of
//! `interfaces/cli/commands/work_order_dispatch.py`, the locations Python resolves, and the
//! documents on the right streams with Python's line endings.
//!
//! The rule is the one of `compat.rs`: anything this module does not carry exactly returns `None`
//! (exit 78) BEFORE it has read a database, written a file or printed a byte, and Python answers.
//! What that means here:
//!
//! * ARGUMENTS. Only the long flags spelled exactly (`--flag value` or `--flag=value`), each at
//!   most once. argparse also takes abbreviations, a value that starts with `-`, `--`, `-h`,
//!   an empty value for most flags, and options before the subcommand's words in any order; the
//!   parser here takes none of that. `--home` is the only global flag and must precede
//!   `work-order`. A flag Python has and this does not carry (`--planning-root`, `--checkout`
//!   for a start that binds, `--scaffold-test`) is declined.
//! * LOCATIONS. Python resolves the home, the source root and the pack manifest from `--home`,
//!   `--source-root`, `DREAM_STUDIO_SOURCE_ROOT` and the code root of the interpreter running it.
//!   Rust cannot see that interpreter. The Python router (`interfaces/cli/ds_route.py`) can, so it
//!   hands over its code root in `DS_ROUTER_CODE_ROOT` after checking that no pack catalog is
//!   importable; without that variable (a launcher that skipped Python) every verb here is
//!   declined. `--home` is required: an installed app defaults to the home recorded in its venv.
//! * THE AUTHORITY. It must exist, hold `_schema_version`, and be at a version Python would not
//!   migrate on connect (at least the shipped `.released_version`, at most the newest migration
//!   file of that code root, no activation file beside it).
//! * PACKS. A work order type that is not one of the ten built-ins, and a catalog
//!   (`DREAM_STUDIO_CATALOG_ROOT`, `packs.yaml` in the code root) are declined.
//! * BOUND CHECKOUTS. The doors refuse a bound checkout and a start from another checkout of the
//!   registered repository before they write (`DoorError::Refused`); that is exit 78 here.
//!
//! Python's `--type` and `--priority` are argparse `choices`: a value outside them is a usage
//! error (exit 2, a usage text) which this module does not reproduce, so it declines.

use std::collections::HashMap;
use std::path::{Path, PathBuf};

use ds_doors::{close, create, start, tasks, DoorError, Env as DoorEnv};
use serde_json::{json, Value};

use crate::compat::{has_authority_schema, Env, Outcome};

/// The (verb, positional count, flags) this module answers. A flag is `(name, takes_value)`.
type Flags = &'static [(&'static str, bool)];

const START: Flags = &[
    ("--in-sequence", false),
    ("--accept-structure", true),
    ("--checkout", true),
];
const CREATE: Flags = &[
    ("--milestone", true),
    ("--title", true),
    ("--description", true),
    ("--type", true),
    ("--priority", true),
    ("--originating-symptom", true),
    ("--module-boundary", true),
];
const ADD_TASK: Flags = &[
    ("--title", true),
    ("--description", true),
    ("--acceptance", true),
    ("--why", true),
    ("--project", true),
];
const NONE: Flags = &[];

/// Every verb: its name, how many positional arguments it takes, its flags.
const VERBS: &[(&str, usize, Flags)] = &[
    ("start", 1, START),
    ("task-start", 2, NONE),
    ("task-done", 2, NONE),
    ("create", 1, CREATE),
    ("add-task", 1, ADD_TASK),
    // `close` takes no flag: each of Python's (`--force`, `--owner-answer`, `--skip-verify`,
    // `--accept-structure`, `--planning-root`, `--message`) is declined.
    ("close", 1, NONE),
];

/// The verbs this module answers, as `["work-order", verb]` route prefixes.
pub const VERB_ROUTES: &[&[&str]] = &[
    &["work-order", "start"],
    &["work-order", "task-start"],
    &["work-order", "task-done"],
    &["work-order", "create"],
    &["work-order", "add-task"],
    &["work-order", "close"],
];

const PRIORITIES: &[&str] = &["blocker", "defect", "normal", "backlog"];

/// The router's own code root: the directory its `core` package is in, handed over after it
/// checked that no pack catalog is importable.
pub const ROUTER_CODE_ROOT: &str = "DS_ROUTER_CODE_ROOT";

/// The router's own interpreter (`sys.executable`): a close runs each TEST-CHECK under it, as
/// Python's `verify_executor` does, so Rust cannot close without being told which one.
pub const ROUTER_PYTHON: &str = "DS_ROUTER_PYTHON";

/// Python's `_TEST_CHECK_TIMEOUT`, in seconds.
const TEST_CHECK_TIMEOUT: u64 = 300;

/// What the command line carried, once it fits the contract.
#[derive(Debug, PartialEq, Eq)]
struct Line {
    verb: &'static str,
    positionals: Vec<String>,
    flags: HashMap<&'static str, String>,
    switches: Vec<&'static str>,
}

impl Line {
    fn flag(&self, name: &str) -> Option<&str> {
        self.flags.get(name).map(String::as_str)
    }
    fn switch(&self, name: &str) -> bool {
        self.switches.contains(&name)
    }
}

/// An argument argparse could read as a flag, or that this port does not carry as a value.
fn is_plain(value: &str) -> bool {
    !value.starts_with('-')
}

/// `--home` (before the command) and the words after it, or `None` when the line is not a
/// `work-order` one this module reads.
fn split_home(args: &[String]) -> Option<(Option<String>, &[String])> {
    match args {
        [flag, value, rest @ ..] if flag == "--home" => Some((Some(value.clone()), rest)),
        [joined, rest @ ..] if joined.starts_with("--home=") => {
            Some((Some(joined["--home=".len()..].to_string()), rest))
        }
        _ => Some((None, args)),
    }
}

/// Is this a `work-order` line naming one of this module's verbs (so this module, not the other
/// routes in `compat::run`, decides it)? `work-order list` and the other reads are not.
pub fn claims(args: &[String]) -> bool {
    split_home(args).is_some_and(|(_, rest)| {
        matches!(rest, [word, verb, ..] if word == "work-order" && VERBS.iter().any(|(n, _, _)| n == verb))
    })
}

/// Read the arguments after `work-order` against the verb's contract.
fn parse(rest: &[String]) -> Option<Line> {
    let (verb, rest) = rest.split_first()?;
    let (name, arity, spec) = VERBS.iter().find(|(n, _, _)| n == verb)?;
    let mut line = Line {
        verb: name,
        positionals: Vec::new(),
        flags: HashMap::new(),
        switches: Vec::new(),
    };
    let mut it = rest.iter();
    while let Some(arg) = it.next() {
        if !arg.starts_with('-') {
            // Positionals and flags interleave only where argparse reads them the same way:
            // a verb with two positionals takes both before any flag (it has no flags).
            line.positionals.push(arg.clone());
            continue;
        }
        let (flag, inline) = match arg.split_once('=') {
            Some((f, v)) => (f, Some(v.to_string())),
            None => (arg.as_str(), None),
        };
        let (known, takes_value) = spec.iter().find(|(f, _)| *f == flag)?;
        let known: &'static str = known;
        if line.flags.contains_key(known) || line.switches.contains(&known) {
            return None; // repeated: argparse keeps the last, this does not guess
        }
        if *takes_value {
            let value = match inline {
                Some(v) => v,
                None => it.next()?.clone(),
            };
            line.flags.insert(known, value);
        } else if inline.is_some() {
            return None;
        } else {
            line.switches.push(known);
        }
    }
    if line.positionals.len() != *arity {
        return None;
    }
    // An empty positional is a value argparse takes; the doors were not compared on one.
    if line
        .positionals
        .iter()
        .any(|p| p.is_empty() || !is_plain(p))
    {
        return None;
    }
    // Required flags (argparse exits 2 without them), values that are not read as flags, and
    // empty values (only `--description` is compared with one).
    let required: &[&str] = match *name {
        "create" => &[
            "--milestone",
            "--title",
            "--description",
            "--module-boundary",
        ],
        "add-task" => &["--title"],
        _ => &[],
    };
    if required.iter().any(|f| !line.flags.contains_key(f)) {
        return None;
    }
    for (flag, value) in &line.flags {
        if !is_plain(value) || (value.is_empty() && *flag != "--description") {
            return None;
        }
    }
    Some(line)
}

/// Resolve a path the way `Path.resolve()` does, without the Windows `\\?\` prefix.
fn resolve(path: &Path, cwd: &Path) -> Option<PathBuf> {
    let joined = if path.is_absolute() {
        path.to_path_buf()
    } else {
        cwd.join(path)
    };
    let real = std::fs::canonicalize(joined).ok()?;
    let text = real.to_string_lossy();
    match text.strip_prefix(r"\\?\") {
        Some(rest) if !rest.starts_with("UNC") => Some(PathBuf::from(rest)),
        _ => Some(real),
    }
}

/// An environment variable as Python's `os.environ.get(name)` truthiness sees it.
fn var(env: &Env, name: &str) -> Option<String> {
    (env.var)(name).filter(|v| !v.is_empty())
}

/// The newest migration file's version in a code root, and its released version.
fn shipped_versions(code_root: &Path) -> Option<(i64, i64)> {
    let dir = code_root
        .join("core")
        .join("event_store")
        .join("migrations");
    let mut newest = 0i64;
    for entry in std::fs::read_dir(&dir).ok()? {
        let name = entry.ok()?.file_name().to_string_lossy().into_owned();
        if name.ends_with(".sql") && name.starts_with(|c: char| c.is_ascii_digit()) {
            let digits: String = name.chars().take_while(char::is_ascii_digit).collect();
            newest = newest.max(digits.parse().ok()?);
        }
    }
    let released = std::fs::read_to_string(dir.join(".released_version"))
        .ok()?
        .trim()
        .parse()
        .ok()?;
    Some((newest, released))
}

fn applied_version(db: &Path) -> Option<i64> {
    let conn =
        rusqlite::Connection::open_with_flags(db, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)
            .ok()?;
    conn.query_row("SELECT MAX(version) FROM _schema_version", [], |r| {
        r.get::<_, Option<i64>>(0)
    })
    .ok()
    .flatten()
}

/// Everything Python resolves before the door runs, or `None` when it cannot be known here.
struct Where {
    db: PathBuf,
    spool: PathBuf,
    source_root: PathBuf,
}

fn locate(home: Option<&str>, env: &Env) -> Option<Where> {
    let code_root = PathBuf::from(var(env, ROUTER_CODE_ROOT)?);
    // A catalog contributes work order types and a manifest that may fail to load.
    if var(env, "DREAM_STUDIO_CATALOG_ROOT").is_some() || code_root.join("packs.yaml").exists() {
        return None;
    }
    let home = resolve(Path::new(home.filter(|h| !h.is_empty())?), &env.cwd)?;
    let db = home.join("state").join("studio.db");
    if !has_authority_schema(&db)
        || home
            .join("state")
            .join("migrations-activated-version")
            .exists()
    {
        return None;
    }
    let (newest, released) = shipped_versions(&code_root)?;
    let applied = applied_version(&db)?;
    if applied < released || applied > newest {
        return None;
    }
    let source_root = match var(env, "DREAM_STUDIO_SOURCE_ROOT") {
        Some(s) => resolve(Path::new(&s), &env.cwd)?,
        None => resolve(&code_root, &env.cwd)?,
    };
    Some(Where {
        spool: home.join("events"),
        db,
        source_root,
    })
}

/// Python's text mode: each `\n` is the platform's line ending on the way out.
fn platform(text: String) -> String {
    if cfg!(windows) {
        text.replace('\n', "\r\n")
    } else {
        text
    }
}

/// What a door printed: its documents (a string is a block of text), in order.
fn printed(docs: &[Value]) -> String {
    let mut out = String::new();
    for doc in docs {
        match doc {
            Value::String(text) => out.push_str(text),
            doc => out.push_str(&ds_doors::render(doc)),
        }
        out.push('\n');
    }
    out
}

fn finish(docs: &[Value], stderr: Vec<String>, ok: bool) -> Outcome {
    let mut err = String::new();
    for line in stderr {
        err.push_str(&line);
        err.push('\n');
    }
    Outcome {
        stdout: platform(printed(docs)),
        stderr: platform(err),
        code: u8::from(!ok),
    }
}

/// `ds.py`'s handler for a door that raised: a JSON document on standard error, exit 1.
fn raised(message: &str) -> Outcome {
    let doc = json!({"ok": false, "error": message});
    Outcome {
        stdout: String::new(),
        stderr: platform(format!("{}\n", ds_doors::render(&doc))),
        code: 1,
    }
}

/// A door that stopped: `None` when the port declines it (nothing written), else what Python
/// prints when its door raises.
fn stopped(error: DoorError) -> Option<Outcome> {
    match error {
        DoorError::Refused(_) => None,
        // A column of a kind the port does not read (a hand-edited authority): Python's answer.
        DoorError::Authority(ds_authority::error::AuthorityError::Unsupported(_)) => None,
        DoorError::Runtime(m) => Some(raised(&m)),
        DoorError::Sqlite(e) => Some(raised(&ds_authority::error::py_message(&e))),
        DoorError::Authority(e) => Some(raised(&e.to_string())),
    }
}

/// Answer `[--home H] work-order <verb> ...`, or `None` (exit 78) when Python must.
pub fn run(args: &[String], env: &Env) -> Option<Outcome> {
    let (home, rest) = split_home(args)?;
    let (word, rest) = rest.split_first()?;
    if word != "work-order" {
        return None;
    }
    let line = parse(rest)?;
    let place = locate(home.as_deref(), env)?;
    let door_env = DoorEnv {
        db: place.db.clone(),
        spool_root: place.spool.clone(),
        clock: ds_doors::Clock::Live,
        ids: ds_doors::Ids::Random,
        cwd: None,
    };
    match line.verb {
        "start" => run_start(&line, &door_env, &place, env),
        "task-start" => {
            let doc = match tasks::start_task(
                &door_env,
                &line.positionals[0],
                &line.positionals[1],
                None,
            ) {
                Ok(doc) => doc,
                Err(e) => return stopped(e),
            };
            Some(finish(
                std::slice::from_ref(&doc),
                vec![],
                ds_doors::is_ok(&doc),
            ))
        }
        "task-done" => {
            let (wo, task) = (&line.positionals[0], &line.positionals[1]);
            let doc = match tasks::mark_task_done(&door_env, wo, task, None) {
                Ok(doc) => doc,
                Err(e) => return stopped(e),
            };
            let ok = ds_doors::is_ok(&doc);
            let docs = tasks::task_done_documents(doc, wo, &place.source_root);
            Some(finish(&docs, vec![], ok))
        }
        "create" => run_create(&line, &door_env),
        "add-task" => run_add_task(&line, &door_env, &place),
        "close" => run_close(&line, &door_env, &place, env),
        _ => None,
    }
}

fn run_start(line: &Line, door_env: &DoorEnv, place: &Where, env: &Env) -> Option<Outcome> {
    if line.flag("--checkout").is_some() {
        return None; // a bound start: the door refuses it too, this just never opens the database
    }
    let opts = start::Options {
        source_root: &place.source_root,
        cwd: &env.cwd,
        in_sequence: line.switch("--in-sequence"),
        accept_structure: line.flag("--accept-structure"),
        checkout: None,
        actor: None,
    };
    match start::start_work_order(door_env, &line.positionals[0], &opts) {
        Ok((doc, notes)) => Some(finish(
            std::slice::from_ref(&doc),
            notes.stderr,
            ds_doors::is_ok(&doc),
        )),
        Err(e) => stopped(e),
    }
}

fn run_close(line: &Line, door_env: &DoorEnv, place: &Where, env: &Env) -> Option<Outcome> {
    let checks = ds_checks::Options {
        python: var(env, ROUTER_PYTHON)?,
        timeout: std::time::Duration::from_secs(TEST_CHECK_TIMEOUT),
    };
    let runner = ds_checks::main_ci::RealRunner;
    let opts = close::Options {
        source_root: &place.source_root,
        planning_root: None,
        unported: close::Unported::default(),
        runner: &runner,
        checks: &checks,
        actor: None,
        certify_on_authored_checks: false,
    };
    match close::close_work_order(door_env, &line.positionals[0], &opts) {
        Ok(closed) => {
            let ok = ds_doors::is_ok(&closed.doc);
            // The next-work-order block follows the document only on a close that happened.
            let mut stderr = closed.stderr_before;
            if ok {
                stderr.extend(closed.stderr_after);
            }
            Some(finish(std::slice::from_ref(&closed.doc), stderr, ok))
        }
        Err(e) => stopped(e),
    }
}

fn run_create(line: &Line, door_env: &DoorEnv) -> Option<Outcome> {
    let work_order_type = line.flag("--type").unwrap_or("infrastructure");
    let priority = line.flag("--priority").unwrap_or("normal");
    if !start::BUILTIN_TYPES.contains(&work_order_type) || !PRIORITIES.contains(&priority) {
        return None;
    }
    let w = create::NewWorkOrder {
        project_id: &line.positionals[0],
        milestone_id: line.flag("--milestone"),
        title: line.flag("--title")?,
        description: line.flag("--description")?,
        work_order_type: Some(work_order_type),
        priority,
        originating_symptom: line.flag("--originating-symptom"),
        module_boundary: line.flag("--module-boundary"),
        actor: None,
    };
    match create::create_command(door_env, &w) {
        Ok((docs, code)) => Some(finish(&docs, vec![], code == 0)),
        Err(e) => stopped(e),
    }
}

fn run_add_task(line: &Line, door_env: &DoorEnv, place: &Where) -> Option<Outcome> {
    let a = create::AddTask {
        work_order_id: &line.positionals[0],
        title: line.flag("--title")?,
        description: line.flag("--description").unwrap_or(""),
        acceptance_criteria: line.flag("--acceptance"),
        why: line.flag("--why"),
        project_id: line.flag("--project"),
        source_root: &place.source_root,
        actor: None,
    };
    match create::add_task_command(door_env, &a) {
        Ok((docs, code)) => Some(finish(&docs, vec![], code == 0)),
        Err(e) => stopped(e),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| s.to_string()).collect()
    }

    fn parsed(list: &[&str]) -> Option<Line> {
        parse(&args(list))
    }

    #[test]
    fn a_line_that_fits_the_contract_parses() {
        let line = parsed(&["start", "w1", "--in-sequence", "--accept-structure=why not"]).unwrap();
        assert_eq!(line.verb, "start");
        assert_eq!(line.positionals, ["w1"]);
        assert!(line.switch("--in-sequence"));
        assert_eq!(line.flag("--accept-structure"), Some("why not"));
        let line = parsed(&["start", "--in-sequence", "w1"]).unwrap();
        assert_eq!(line.positionals, ["w1"]);
        let line = parsed(&["task-done", "w1", "t1"]).unwrap();
        assert_eq!(line.positionals, ["w1", "t1"]);
        let line = parsed(&["close", "w1"]).unwrap();
        assert_eq!(
            (line.verb, line.positionals),
            ("close", vec!["w1".to_string()])
        );
    }

    #[test]
    fn only_the_lifecycle_verbs_are_claimed() {
        for claimed in [
            &["work-order", "start", "w1"][..],
            &["--home", "h", "work-order", "close", "w1"],
            &["work-order", "add-task", "w1", "--title", "T"],
        ] {
            assert!(claims(&args(claimed)), "{claimed:?}");
        }
        // The read commands (`ds-queries`) and anything else are another route's.
        for other in [
            &["work-order", "list"][..],
            &["work-order", "tasks", "w1"],
            &["work-order", "show", "w1"],
            &["work-order"],
            &["task", "list", "w1"],
            &["spool", "ingest"],
        ] {
            assert!(!claims(&args(other)), "{other:?}");
        }
    }

    #[test]
    fn what_argparse_reads_differently_is_declined() {
        for declined in [
            &["start", "w1", "--in-seq"][..],    // an abbreviation
            &["start", "w1", "--in-sequence=1"], // a switch given a value
            &["start", "w1", "--in-sequence", "--in-sequence"], // repeated
            &["start", "w1", "--accept-structure"], // a dangling value
            &["start", "w1", "--accept-structure", "-x"], // a value read as a flag
            &["start", "w1", "--accept-structure", ""], // an empty value
            &["start", "w1", "--planning-root", "p"], // a flag the port does not carry
            &["start", "w1", "-h"],
            &["start", "w1", "--"],
            &["start"],             // a missing positional
            &["start", "w1", "w2"], // an extra positional
            &["start", "-w1"],      // a positional that reads as a flag
            &["start", ""],         // an empty positional
            &["task-done", "w1"],
            &["task-done", "w1", "t1", "--planning-root", "p"],
            &["task-start", "w1", "t1", "extra"],
            &["close"],
            &["close", "w1", "w2"],
            &["close", "w1", "--force"], // every flag close takes is declined
            &["close", "w1", "--skip-verify"],
            &["close", "w1", "--message", "done"],
            &["close", "w1", "--owner-answer", "yes"],
            &["close", "w1", "--accept-structure", "why"],
            &["close", "w1", "--planning-root", "p"],
            &["verify", "w1"], // not a verb here
            &["tasks", "w1"],
            &[],
        ] {
            assert_eq!(parsed(declined), None, "{declined:?}");
        }
    }

    #[test]
    fn required_flags_are_required() {
        let ok = [
            "create",
            "p1",
            "--milestone",
            "m1",
            "--title",
            "T",
            "--description",
            "D",
            "--module-boundary",
            "a/b",
        ];
        assert!(parsed(&ok).is_some());
        for missing in [
            "--milestone",
            "--title",
            "--description",
            "--module-boundary",
        ] {
            let mut list = ok.to_vec();
            let at = list.iter().position(|a| *a == missing).unwrap();
            list.drain(at..at + 2);
            assert_eq!(parsed(&list), None, "without {missing}");
        }
        assert_eq!(parsed(&["add-task", "w1"]), None, "add-task needs --title");
        assert!(parsed(&["add-task", "w1", "--title", "T"]).is_some());
    }

    #[test]
    fn only_a_description_may_be_empty() {
        let line = parsed(&[
            "create",
            "p1",
            "--milestone",
            "m1",
            "--title",
            "T",
            "--description",
            "",
            "--module-boundary",
            "a",
        ]);
        assert_eq!(line.unwrap().flag("--description"), Some(""));
        assert_eq!(
            parsed(&["add-task", "w1", "--title", "T", "--description", ""])
                .unwrap()
                .flag("--description"),
            Some("")
        );
        assert_eq!(parsed(&["add-task", "w1", "--title", ""]), None);
        assert_eq!(
            parsed(&["add-task", "w1", "--title", "T", "--why", ""]),
            None
        );
    }

    #[test]
    fn home_is_taken_only_before_the_command() {
        let line = args(&["--home", "H", "work-order", "start", "w1"]);
        let (home, rest) = split_home(&line).unwrap();
        assert_eq!(home.as_deref(), Some("H"));
        assert_eq!(rest[0], "work-order");
        let (home, _) = split_home(&args(&["--home=H", "work-order", "start", "w1"])).unwrap();
        assert_eq!(home.as_deref(), Some("H"));
        assert!(claims(&args(&["work-order", "start", "w1"])));
        assert!(claims(&args(&["--home", "H", "work-order", "start", "w1"])));
        assert!(!claims(&args(&["spool", "ingest"])));
        // `--home` abbreviated is another word argparse would read; not claimed.
        assert!(!claims(&args(&["--hom", "H", "work-order", "start", "w1"])));
        // After the verb `--home` is an unknown flag, which Python's subparser rejects.
        assert_eq!(parsed(&["start", "w1", "--home", "H"]), None);
        // Another global flag is not carried.
        let line = args(&["--debug", "work-order", "start", "w1"]);
        let (_, rest) = split_home(&line).unwrap();
        assert_eq!(rest[0], "--debug");
        assert!(!claims(&args(&["--debug", "work-order", "start", "w1"])));
    }

    #[test]
    fn text_follows_the_platform_line_ending() {
        let s = platform("a\nb\n".to_string());
        if cfg!(windows) {
            assert_eq!(s, "a\r\nb\r\n");
        } else {
            assert_eq!(s, "a\nb\n");
        }
    }

    #[test]
    fn documents_print_as_python_prints_them() {
        let docs = [json!({"ok": true, "n": 1}), json!("\ntext block")];
        assert_eq!(
            printed(&docs),
            "{\n  \"ok\": true,\n  \"n\": 1\n}\n\ntext block\n"
        );
    }

    #[test]
    fn a_stopped_door_prints_the_json_python_prints_on_standard_error() {
        let out = stopped(DoorError::Runtime("boom".into())).unwrap();
        assert_eq!(out.stdout, "");
        assert_eq!(out.code, 1);
        assert_eq!(
            out.stderr,
            platform("{\n  \"ok\": false,\n  \"error\": \"boom\"\n}\n".into())
        );
        assert_eq!(stopped(DoorError::Refused("not ported".into())), None);
        let unread = ds_authority::error::AuthorityError::Unsupported("a blob".into());
        assert_eq!(stopped(DoorError::Authority(unread)), None);
    }

    fn env_with<'a>(var: &'a dyn Fn(&str) -> Option<String>, cwd: &Path) -> Env<'a> {
        Env {
            var,
            cwd: cwd.to_path_buf(),
        }
    }

    /// A code root with migrations 1..=newest and `.released_version`.
    fn code_root(dir: &Path, newest: i64, released: i64) -> PathBuf {
        let root = dir.join("code");
        let migrations = root.join("core").join("event_store").join("migrations");
        std::fs::create_dir_all(&migrations).unwrap();
        for n in [1, newest] {
            std::fs::write(migrations.join(format!("{n:03}_x.sql")), "").unwrap();
        }
        std::fs::write(
            migrations.join(".released_version"),
            format!("{released}\n"),
        )
        .unwrap();
        root
    }

    fn authority(home: &Path, version: i64) {
        std::fs::create_dir_all(home.join("state")).unwrap();
        let conn = rusqlite::Connection::open(home.join("state").join("studio.db")).unwrap();
        conn.execute(
            "CREATE TABLE _schema_version (version INTEGER PRIMARY KEY, applied_at TEXT)",
            [],
        )
        .unwrap();
        conn.execute("INSERT INTO _schema_version VALUES (?, 'now')", [version])
            .unwrap();
    }

    #[test]
    fn locations_are_known_only_when_everything_python_would_use_is() {
        let dir = tempfile::tempdir().unwrap();
        let root = code_root(dir.path(), 10, 8);
        let home = dir.path().join("home");
        authority(&home, 8);
        let (root_s, home_s) = (
            root.to_string_lossy().into_owned(),
            home.to_string_lossy().into_owned(),
        );
        let with = |extra: &[(&str, &str)]| {
            let extra: Vec<(String, String)> = extra
                .iter()
                .map(|(k, v)| (k.to_string(), v.to_string()))
                .collect();
            let root_s = root_s.clone();
            move |name: &str| {
                if name == ROUTER_CODE_ROOT {
                    return Some(root_s.clone());
                }
                extra
                    .iter()
                    .find(|(k, _)| k == name)
                    .map(|(_, v)| v.clone())
            }
        };
        let located = |var: &dyn Fn(&str) -> Option<String>, home: Option<&str>| {
            locate(home, &env_with(var, dir.path()))
        };
        let plain = with(&[]);
        let place = located(&plain, Some(&home_s)).expect("everything known");
        assert!(place.db.ends_with("state/studio.db") || place.db.ends_with(r"state\studio.db"));
        assert_eq!(place.source_root, resolve(&root, dir.path()).unwrap());
        // No home, an empty home, a home that is not there.
        assert!(located(&plain, None).is_none());
        assert!(located(&plain, Some("")).is_none());
        assert!(located(&plain, Some("nowhere")).is_none());
        // Without the router's code root, no answer at all.
        let none = |_: &str| None;
        assert!(located(&none, Some(&home_s)).is_none());
        // ... even from a working directory that happens to hold a code root.
        assert!(locate(Some(&home_s), &env_with(&none, &root)).is_none());
        // A catalog, however named.
        let catalog = with(&[("DREAM_STUDIO_CATALOG_ROOT", "/c")]);
        assert!(located(&catalog, Some(&home_s)).is_none());
        std::fs::write(root.join("packs.yaml"), "").unwrap();
        assert!(located(&plain, Some(&home_s)).is_none());
        std::fs::remove_file(root.join("packs.yaml")).unwrap();
        // The source root follows the environment variable when it is set.
        let src = dir.path().join("src");
        std::fs::create_dir_all(&src).unwrap();
        let sourced = with(&[("DREAM_STUDIO_SOURCE_ROOT", src.to_str().unwrap())]);
        let sourced: &dyn Fn(&str) -> Option<String> = &sourced;
        assert_eq!(
            located(sourced, Some(&home_s)).unwrap().source_root,
            resolve(&src, dir.path()).unwrap()
        );
        // A migration Python would apply on connect (below the released version), a schema
        // newer than the code, an activation record.
        for (applied, ok) in [(7, false), (8, true), (10, true), (11, false)] {
            authority(&dir.path().join(format!("h{applied}")), applied);
            let h = dir.path().join(format!("h{applied}"));
            assert_eq!(
                located(&plain, h.to_str()).is_some(),
                ok,
                "applied {applied}"
            );
        }
        std::fs::write(home.join("state").join("migrations-activated-version"), "9").unwrap();
        assert!(located(&plain, Some(&home_s)).is_none());
    }

    #[test]
    fn a_type_or_priority_python_would_judge_is_declined_before_anything_is_read() {
        let line = |extra: &[&str]| {
            let mut v = vec![
                "create",
                "p1",
                "--milestone",
                "m1",
                "--title",
                "T",
                "--description",
                "D",
                "--module-boundary",
                "a",
            ];
            v.extend_from_slice(extra);
            parsed(&v).unwrap()
        };
        let db = DoorEnv::live(PathBuf::from("/no/such.db"), PathBuf::from("/no/spool"));
        // A pack's type (or a typo argparse refuses) and a priority outside the choices.
        assert_eq!(run_create(&line(&["--type", "pack_type"]), &db), None);
        assert_eq!(run_create(&line(&["--priority", "urgent"]), &db), None);
        // A built-in goes on to the door, which fails on this missing database: that is an
        // answer, not a decline.
        assert!(run_create(&line(&["--type", "ui_page"]), &db).is_some());
    }
}
