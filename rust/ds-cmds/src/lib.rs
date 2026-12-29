//! `ds-cmds`: the small, self-contained `ds` command groups, in Rust.
//!
//! Each command here is one the Python CLI answers from the home's own files and databases
//! alone: `ds config`, `ds diagnostics`, `ds escalation`, `ds status`, ... The module for a
//! command carries Python's argparse contract exactly (see [`args`]) and prints what Python
//! prints. Anything it cannot carry exactly (an option spelling argparse would interpret, a
//! stored value this port cannot render the way Python does, a home only Python can name) it
//! declines: [`answer`] returns `None` before anything was read from standard input, written to
//! a file or printed, and the caller then runs Python.
//!
//! Commands that do not live here, and why, are listed in `rust/CUTOVER.md`.

pub mod args;
pub mod config;
pub mod diagnostics;
pub mod escalation;
pub mod files;
pub mod lifecycle;
pub mod pyout;
pub mod runtime;
pub mod status;

use std::path::{Path, PathBuf};

use ds_projections::Instant;
use rusqlite::{Connection, OpenFlags};

/// What a command printed and how it ended.
#[derive(Debug, PartialEq, Eq, Default)]
pub struct Answer {
    pub stdout: String,
    pub stderr: String,
    pub code: u8,
}

impl Answer {
    pub fn out(stdout: String) -> Option<Answer> {
        Some(Answer {
            stdout,
            stderr: String::new(),
            code: 0,
        })
    }

    pub fn with_code(stdout: String, code: u8) -> Option<Answer> {
        Some(Answer {
            stdout,
            stderr: String::new(),
            code,
        })
    }
}

/// The process the command runs in, as arguments so a test can pin each part.
pub struct Ctx<'a> {
    pub var: &'a dyn Fn(&str) -> Option<String>,
    pub cwd: PathBuf,
    pub now: &'a dyn Fn() -> Instant,
    pub new_id: &'a dyn Fn() -> String,
    /// Standard input, read only by a command that has decided to answer.
    pub stdin: &'a dyn Fn() -> Vec<u8>,
}

impl Ctx<'_> {
    /// An environment variable as Python's `if os.environ.get(name):` sees it: empty is unset.
    pub fn set(&self, name: &str) -> Option<String> {
        (self.var)(name).filter(|v| !v.is_empty())
    }

    /// `datetime.now(UTC).isoformat()`.
    pub fn isoformat(&self) -> String {
        (self.now)().isoformat()
    }

    /// `datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")`.
    pub fn slug(&self) -> String {
        let iso = self.isoformat();
        let compact: String = iso
            .chars()
            .take(19)
            .filter(|c| c.is_ascii_digit() || *c == 'T')
            .collect();
        format!("{compact}Z")
    }
}

/// The command paths answered here. The launcher keeps its own list (`ROUTED_ARGS` in
/// `interfaces/cli/ds_route.py`): these are command PREFIXES whose remaining arguments this
/// crate parses itself, declining the ones it does not carry.
pub const ROUTES: &[&[&str]] = &[
    &["config", "show"],
    &["config", "set"],
    &["diagnostics", "list"],
    &["diagnostics", "clear"],
    &["escalation", "list"],
    &["escalation", "status"],
    &["escalation", "resolve"],
    &["status"],
    &["restore-check"],
    &["restore"],
    &["backup"],
    &["files", "list"],
    &["files", "read"],
    &["files", "write"],
    &["files", "add"],
    &["repair"],
    &["update"],
];

/// A path as given, made absolute against the working directory.
pub fn absolute(path: &str, cwd: &Path) -> PathBuf {
    let p = Path::new(path);
    if p.is_absolute() {
        p.to_path_buf()
    } else {
        cwd.join(p)
    }
}

/// True when the file is a database the migrations ran on (it has `_schema_version`), which
/// is the one case Python's creation and lost-authority guards cannot refuse.
pub fn has_authority_schema(db: &Path) -> bool {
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

/// The real clock, real ids and the real standard input: what `ds-rs ds` runs with.
pub mod live {
    use ds_projections::Instant;

    pub fn now() -> Instant {
        Instant::now()
    }

    pub fn new_id() -> String {
        uuid::Uuid::new_v4().to_string()
    }

    pub fn stdin() -> Vec<u8> {
        let mut bytes = Vec::new();
        let _ = std::io::Read::read_to_end(&mut std::io::stdin(), &mut bytes);
        bytes
    }
}

/// Where a command reads and writes, as `--home` (else the environment) decides.
pub struct Where {
    /// The Dream Studio home.
    pub home: PathBuf,
    /// `<home>/state/studio.db`: what `state_dir() / "studio.db"` and
    /// `resolve_installed_runtime_paths(...).sqlite_path` name.
    pub db: PathBuf,
    /// What `_default_db_path()` names: `DREAM_STUDIO_DB_PATH`, else `db`. The authority guard
    /// and the spool ingest use this one.
    pub authority: PathBuf,
    /// The spool root: `DS_SPOOL_ROOT`, else `<home>/events`.
    pub spool: PathBuf,
}

/// `--home` wins over the environment (`_home_environment` overwrites every variable); without
/// it each variable names its own location and the home is the one a command needs. An empty
/// `--home`, a home spelled with `~`, or no home at all is Python's to resolve.
pub fn locate(home_flag: Option<&str>, ctx: &Ctx) -> Option<Where> {
    if let Some(h) = home_flag {
        if h.is_empty() {
            return None; // Python: `Path(args.home) if args.home else None`
        }
        let home = ds_doors::roots::resolve_path(&absolute(h, &ctx.cwd));
        return Some(Where {
            db: home.join("state").join("studio.db"),
            authority: home.join("state").join("studio.db"),
            spool: home.join("events"),
            home,
        });
    }
    let home = ctx.set("DREAM_STUDIO_HOME")?;
    if home.starts_with('~') {
        return None; // Python expands it; this does not
    }
    let home = absolute(&home, &ctx.cwd);
    let db = home.join("state").join("studio.db");
    Some(Where {
        authority: ctx
            .set("DREAM_STUDIO_DB_PATH")
            .map(|p| absolute(&p, &ctx.cwd))
            .unwrap_or_else(|| db.clone()),
        spool: ctx
            .set("DS_SPOOL_ROOT")
            .map(|p| absolute(&p, &ctx.cwd))
            .unwrap_or_else(|| home.join("events")),
        db,
        home,
    })
}

/// `--home VALUE` / `--home=VALUE` at the front of the line (the only place argparse takes a
/// global option relative to the command), and the rest.
pub fn split_home(args: &[String]) -> Option<(Option<&str>, &[String])> {
    match args.first() {
        Some(first) if first == "--home" => Some((Some(args.get(1)?.as_str()), &args[2..])),
        Some(first) if first.starts_with("--home=") => {
            Some((Some(&first["--home=".len()..]), &args[1..]))
        }
        _ => Some((None, args)),
    }
}

/// Does the line start (after an optional `--home`) with one of [`ROUTES`]?
pub fn handles(args: &[String]) -> bool {
    let Some((_, rest)) = split_home(args) else {
        return false;
    };
    ROUTES
        .iter()
        .any(|route| rest.len() >= route.len() && route.iter().zip(rest).all(|(a, b)| a == b))
}

/// Answer one `ds` invocation (the arguments after the program name), or `None` when it is not
/// one this crate answers identically.
pub fn answer(args: &[String], ctx: &Ctx) -> Option<Answer> {
    let (home, rest) = split_home(args)?;
    let words: Vec<&str> = rest.iter().take(2).map(String::as_str).collect();
    match words[..] {
        ["config", "show"] => config::show(home, &rest[2..], ctx),
        ["config", "set"] => config::set(home, &rest[2..], ctx),
        ["diagnostics", "list"] => diagnostics::list(home, &rest[2..], ctx),
        ["diagnostics", "clear"] => diagnostics::clear(home, &rest[2..], ctx),
        ["escalation", "list"] => escalation::list(home, &rest[2..], ctx),
        ["escalation", "status"] => escalation::status(home, &rest[2..], ctx),
        ["escalation", "resolve"] => escalation::resolve(home, &rest[2..], ctx),
        ["status", ..] => status::status(home, &rest[1..], ctx),
        ["restore-check", ..] => lifecycle::restore_check(home, &rest[1..], ctx),
        ["restore", ..] => lifecycle::restore(home, &rest[1..], ctx),
        ["repair", ..] => runtime::repair(home, &rest[1..], ctx),
        ["update", ..] => runtime::update(home, &rest[1..], ctx),
        ["backup", ..] => lifecycle::backup(home, &rest[1..], ctx),
        ["files", "list"] => files::list(home, &rest[2..], ctx),
        ["files", "read"] => files::read(home, &rest[2..], ctx),
        ["files", "write"] => files::write(home, &rest[2..], ctx),
        ["files", "add"] => files::add(home, &rest[2..], ctx),
        _ => None,
    }
}

/// Open an existing database read-write without creating it: `connect_existing`'s `mode=rw`.
pub fn open_existing(db: &Path) -> Option<Connection> {
    let conn = Connection::open_with_flags(
        db,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_URI,
    )
    .ok()?;
    conn.busy_timeout(std::time::Duration::from_secs(30)).ok()?;
    Some(conn)
}
