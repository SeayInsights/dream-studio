//! `ds-doors`: the authoring and lifecycle doors of `ds work-order`, in Rust.
//!
//! A door is the one place that validates a request, emits the canonical event through the
//! spool, and (for the doors that do) ingests and projects it so the row is readable on
//! return. `ds-authority` holds the vocabulary, the transition table and the event-to-row
//! replay; this crate is the part Python keeps in `core/work_orders/{mutations,start*,
//! close*,admission}.py`: the read of the current state, the refusals with their wording,
//! the event the door emits, the direct write some doors make beside the event, and the
//! document the command prints.
//!
//! Every door returns the document Python's CLI prints (`json.dumps(result, indent=2)`) as a
//! [`serde_json::Value`] with the keys in Python's order; `ok: false` is exit code 1.
//!
//! Time and ids are arguments ([`Env`]), as in the other ports, so a parity test can pin both
//! and compare the rows, the spool file and the document with what Python produced.

use std::cell::Cell;
use std::path::PathBuf;

use ds_projections::Instant;
use serde_json::Value;
use thiserror::Error;

pub mod active_task;
pub mod admission;
pub mod amend;
pub mod boundary;
pub mod briefs;
pub mod carry;
mod carry_stuck;
pub mod claims;
pub mod cli;
pub mod clients;
pub mod close;
pub mod common;
pub mod create;
pub mod delete;
pub mod emit;
pub mod gate;
pub mod gitx;
pub mod impact;
pub mod milestones;
pub mod ordering;
pub mod probe;
pub mod profiles;
pub mod projects;
pub mod pyfmt;
pub mod roots;
pub mod start;
pub mod status;
pub mod symptom;
pub mod tasks;
pub mod usage;

/// Where a door's time comes from.
pub enum Clock {
    Live,
    Fixed(Instant),
}

/// Where a door's ids come from: random UUIDs, or `00000000-0000-0000-0000-<n>` counting up
/// from a start value (what the Python harness patches `uuid.uuid4` to).
pub enum Ids {
    Random,
    Counter(Cell<u128>),
}

/// Everything a door needs from outside: the authority, the spool, the clock and the ids.
pub struct Env {
    pub db: PathBuf,
    pub spool_root: PathBuf,
    pub clock: Clock,
    pub ids: Ids,
    /// The directory the command was run from. Python's git calls with no root run there
    /// (`subprocess.run(cwd=None)`); `None` means this process's own directory.
    pub cwd: Option<PathBuf>,
}

impl Env {
    /// The real clock and random ids.
    pub fn live(db: PathBuf, spool_root: PathBuf) -> Env {
        Env {
            db,
            spool_root,
            clock: Clock::Live,
            ids: Ids::Random,
            cwd: None,
        }
    }

    pub fn instant(&self) -> Instant {
        match self.clock {
            Clock::Live => Instant::now(),
            Clock::Fixed(i) => i,
        }
    }

    /// `datetime.now(UTC).isoformat()`.
    pub fn now(&self) -> String {
        self.instant().isoformat()
    }

    /// `str(uuid.uuid4())`.
    pub fn new_id(&self) -> String {
        match &self.ids {
            Ids::Random => uuid::Uuid::new_v4().to_string(),
            Ids::Counter(c) => {
                let n = c.get();
                c.set(n + 1);
                uuid::Uuid::from_u128(n).to_string()
            }
        }
    }
}

/// What stops a door before it has a document to print. Python raises in each of these (a
/// traceback and exit 1); `Refused` is what this port declines to do and says so.
#[derive(Debug, Error)]
pub enum DoorError {
    #[error("{0}")]
    Runtime(String),
    #[error("sqlite: {0}")]
    Sqlite(#[from] rusqlite::Error),
    #[error("{0}")]
    Authority(#[from] ds_authority::AuthorityError),
    /// A path of the Python door this port does not carry. Nothing has been written.
    #[error("not ported: {0}")]
    Refused(String),
}

pub type Result<T> = std::result::Result<T, DoorError>;

/// The environment variable the harness sets in every run it launches
/// (`core/verified_runs/run_id.py`).
pub const RUN_ID_ENV: &str = "DS_RUN_ID";

/// Rule `tests-run-by-a-different-agent`. Inside a launched run the Python door stamps the run id
/// on the events it writes (`trace.author_run`), and that stamp is what the close gates derive a
/// work order's authors from. This port does not write it, so an event written here from inside a
/// launched run would read as an unknown author and the run could never be shown to be someone
/// other than the verifier. It declines, before it has written anything, and Python answers.
pub fn refuse_inside_a_launched_run(door: &str) -> Result<()> {
    if std::env::var(RUN_ID_ENV).is_ok_and(|v| !v.trim().is_empty()) {
        return Err(DoorError::Refused(format!(
            "{door} runs inside a launched run ({RUN_ID_ENV} is set); the Python door records \
             which run made the write, this one does not (run the Python `ds`)"
        )));
    }
    Ok(())
}

/// `f"{type(exc).__name__}: {exc}"[:200]`.
pub fn exc_text(class: &str, message: &str) -> String {
    let full = format!("{class}: {message}");
    full.chars().take(200).collect()
}

/// `exc_text` for a SQLite failure.
pub fn sqlite_exc_text(e: &rusqlite::Error) -> String {
    exc_text(
        ds_authority::error::py_exception_class(e),
        &ds_authority::error::py_message(e),
    )
}

/// Open the authority read-write for a door. Python's `_require_db` refuses a database that
/// is not there before anything else; `_connect` then turns foreign keys on and waits up to
/// 30 seconds for a lock.
pub fn open(env: &Env) -> Result<rusqlite::Connection> {
    if !env.db.exists() {
        return Err(DoorError::Runtime(
            "Dream Studio SQLite authority is missing. Run `ds migrate init` first.".into(),
        ));
    }
    let conn = rusqlite::Connection::open_with_flags(
        &env.db,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_WRITE | rusqlite::OpenFlags::SQLITE_OPEN_URI,
    )?;
    conn.busy_timeout(std::time::Duration::from_secs(30))?;
    conn.pragma_update(None, "foreign_keys", "ON")?;
    // Python's `_connect` also puts the file in WAL mode (a no-op once it is).
    conn.pragma_update(None, "journal_mode", "WAL")?;
    Ok(conn)
}

/// `json.dumps(result, indent=2)`: the document a door prints.
pub fn render(doc: &Value) -> String {
    pyfmt::dumps_indent2(doc)
}

/// Is the document an `ok` one (exit code 0)?
pub fn is_ok(doc: &Value) -> bool {
    doc.get("ok")
        .map(|v| v == &Value::Bool(true))
        .unwrap_or(false)
}
