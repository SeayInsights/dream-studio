//! `ds-rs`: the Rust port's command line.
//!
//! ```text
//! ds-rs db migrate|schema-version|schema-dump --db FILE
//! ds-rs db rollback --db FILE (--to VERSION | --steps N) --confirm-schema-rollback
//! ds-rs events write|submit|query --db FILE
//! ds-rs spool write|ingest --root DIR
//! ds-rs projections list|run|rebuild --db FILE
//! ds-rs work-order gates|tasks-done --db FILE ID | work-order artifact get|set|list --db FILE ...
//! ds-rs work-order start|task-start|task-done|create|add-task --db FILE ...   the lifecycle doors (events + rows)
//! ds-rs usage record|gate record --db FILE ...   the session usage and gate reports (event + ingest)
//! ds-rs work-order run-checks --db FILE ID [--project-root DIR] [--gate executable_ac|all_tests_pass]
//! ds-rs ast functions FILE | ast diff BEFORE AFTER
//! ds-rs repo-map ROOT [--cache FILE]
//! ds-rs egress --allow HOST... [--port N]... [--trace FILE] [--allow-private] [--bind ADDR]
//! ds-rs context ROOT FILE SYMBOL [--cache FILE] [--max-source-lines N] ...
//! ds-rs contain --output FILE            run the command in the JSON spec on stdin under containment
//! ds-rs ds [--home DIR] spool ingest      the Python `ds` invocation, answered as Python answers it
//! ds-rs ds --routes                       which `ds` commands that is (JSON list of command words)
//! ```
//!
//! Every command above `ds` prints one JSON document on stdout; an error goes to stderr with exit
//! code 1. `ds-rs ds` is the exception: it exists so the `ds` launcher can hand a command to Rust
//! without changing what it prints, and it prints what the Python command prints (see
//! `compat.rs`). It exits 78 and prints nothing when the invocation is not one it answers.

mod compat;
mod compat_doors;
mod compat_wo;
mod compat_work_order;
mod wo_args;

use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use clap::{Args, Parser, Subcommand};
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};

#[derive(Parser)]
#[command(name = "ds-rs", version, about = "Dream Studio, Rust port")]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// The schema: migrate a database, read its version, dump its objects.
    #[command(subcommand)]
    Db(Db),
    /// Canonical events: write, validate and write, read.
    #[command(subcommand)]
    Events(Events),
    /// The file spool in front of the database.
    #[command(subcommand)]
    Spool(Spool),
    /// The projection engine.
    #[command(subcommand)]
    Projections(Projections),
    /// Work orders: the non-executing close-gate preview, the task gate, stored artifacts.
    #[command(subcommand)]
    WorkOrder(WorkOrder),
    /// Token counts a session reported: `ds usage record`.
    #[command(subcommand)]
    Usage(Usage),
    /// Gate decisions a session made: `ds gate record`.
    #[command(subcommand)]
    Gate(Gate),
    /// Function-level analysis of source files (Python, JavaScript, TypeScript, Rust).
    #[command(subcommand)]
    Ast(Ast),
    /// Every function of every source file under a directory, honouring .gitignore.
    RepoMap {
        root: PathBuf,
        /// Keep per-file results here and analyse only the files that changed since.
        #[arg(long)]
        cache: Option<PathBuf>,
    },
    /// A forward proxy that allows only the listed hosts and traces every attempt. Prints
    /// `{"addr", "port"}` once it listens, runs until standard input closes.
    Egress {
        /// A host that may be reached: `example.com` or `*.example.com`.
        #[arg(long, required = true)]
        allow: Vec<String>,
        /// A port that may be reached (default 80 and 443).
        #[arg(long = "port")]
        ports: Vec<u16>,
        /// Append one JSON line per attempt here.
        #[arg(long)]
        trace: Option<PathBuf>,
        /// Also reach loopback and private addresses.
        #[arg(long)]
        allow_private: bool,
        /// Listen on this address instead of loopback (a sidecar container reached over an internal
        /// network listens on 0.0.0.0).
        #[arg(long, default_value = "127.0.0.1")]
        bind: std::net::IpAddr,
    },
    /// Run one command under containment and print how it ended. The command is the JSON document
    /// on standard input: `{"argv": [...], "cwd": "...", "env": {...}, "timeout_s": 60.0,
    /// "memory_bytes": null}` (`env` replaces the environment whole; only `argv` is required).
    /// Its standard output and standard error, interleaved as written, go to `--output` as raw
    /// bytes. Prints `{"exit_code", "signal", "timed_out", "elapsed_s", "output_bytes", "output_error"}` and exits 0
    /// whatever the command's own verdict was; exits 1 with nothing run when it could not be started.
    Contain {
        #[arg(long)]
        output: PathBuf,
    },
    /// What to read about one function: its source, what it calls, what calls it.
    Context {
        root: PathBuf,
        /// The file, relative to the root.
        file: String,
        /// The function's qualified name, such as `Class.method`.
        symbol: String,
        #[arg(long)]
        cache: Option<PathBuf>,
        #[arg(long, default_value_t = 120)]
        max_source_lines: usize,
        #[arg(long, default_value_t = 10)]
        max_callers: usize,
        #[arg(long, default_value_t = 20)]
        max_callees: usize,
        #[arg(long, default_value_t = 3)]
        max_definitions: usize,
    },
}

#[derive(Subcommand)]
enum Ast {
    /// The functions a file defines, with their hashes and fingerprints.
    Functions { file: PathBuf },
    /// What changed between two versions of a file.
    Diff { before: PathBuf, after: PathBuf },
}

#[derive(Args)]
struct DbPath {
    /// The SQLite database.
    #[arg(long)]
    db: PathBuf,
}

#[derive(Subcommand)]
enum Db {
    /// Apply the migrations to a database, creating it if needed.
    Migrate {
        #[command(flatten)]
        db: DbPath,
        #[arg(
            long,
            env = "DS_MIGRATIONS_DIR",
            default_value = "core/event_store/migrations"
        )]
        migrations: PathBuf,
        /// Stop at this migration number.
        #[arg(long)]
        target: Option<i64>,
    },
    /// Revert the newest migrations with the paired reverse files in `<migrations>/rollback`.
    ///
    /// Refuses without `--confirm-schema-rollback`, and on a database that is the installed
    /// authority, looks in use, does not exist or is not a migrated authority; reverse files
    /// exist from migration 154 on, so nothing can be rolled back past 153. All or nothing.
    Rollback {
        #[command(flatten)]
        db: DbPath,
        #[arg(
            long,
            env = "DS_MIGRATIONS_DIR",
            default_value = "core/event_store/migrations"
        )]
        migrations: PathBuf,
        /// Revert every migration above this version.
        #[arg(long, conflicts_with = "steps", required_unless_present = "steps")]
        to: Option<i64>,
        /// Revert the newest N migrations.
        #[arg(long)]
        steps: Option<usize>,
        /// Say that the schema of this database may change and that data in what a reverse
        /// drops is lost.
        #[arg(long)]
        confirm_schema_rollback: bool,
    },
    /// The highest migration the database has applied.
    SchemaVersion(DbPath),
    /// Every table, index, view and trigger, with its SQL.
    SchemaDump(DbPath),
}

#[derive(Subcommand)]
enum Events {
    /// Write one envelope straight to the dual-canonical tables, without validating it.
    Write {
        #[command(flatten)]
        db: DbPath,
        /// The envelope (JSON); standard input when omitted.
        #[arg(long)]
        event: Option<PathBuf>,
    },
    /// Validate one envelope and write it; an invalid one is refused and, unless
    /// `--no-failure-events`, an `event.validation.failed` event is written in its place.
    Submit {
        #[command(flatten)]
        db: DbPath,
        #[arg(long)]
        event: Option<PathBuf>,
        #[arg(
            long,
            env = "DS_EVENT_TAXONOMY",
            default_value = "docs/canonical/event_taxonomy_v1.json"
        )]
        taxonomy: PathBuf,
        #[arg(
            long,
            env = "DS_EVENT_SCHEMA",
            default_value = "docs/canonical/canonical_event_v1_schema.json"
        )]
        schema: PathBuf,
        #[arg(long)]
        no_failure_events: bool,
    },
    /// Read events, newest first.
    Query {
        #[command(flatten)]
        db: DbPath,
        /// SQL LIKE pattern; `%` is a wildcard.
        #[arg(long = "type")]
        event_type: Option<String>,
        #[arg(long)]
        start: Option<String>,
        #[arg(long)]
        end: Option<String>,
        #[arg(long, default_value_t = 100)]
        limit: i64,
        /// Match a trace field, `KEY=VALUE`; repeatable.
        #[arg(long = "trace")]
        trace: Vec<String>,
    },
}

#[derive(Subcommand)]
enum Spool {
    /// Put one envelope in the spool inbox.
    Write {
        #[arg(long)]
        root: PathBuf,
        /// The envelope (JSON); standard input when omitted.
        file: Option<PathBuf>,
    },
    /// Move everything in the inbox into the database.
    Ingest {
        #[arg(long)]
        root: PathBuf,
        #[command(flatten)]
        db: DbPath,
    },
}

#[derive(Subcommand)]
enum WorkOrder {
    /// Every close gate that is a function of the database, evaluated without running anything
    /// (the non-executing preview behind the MCP server's `ds_gate_check`). Read-only. Gates that need a
    /// subprocess, git, a network call or a file on disk are reported as `not_run`.
    Gates {
        #[command(flatten)]
        db: DbPath,
        work_order_id: String,
        /// The work-order types whose closing stales a locked design brief (default: the
        /// built-in `saas_feature,ui_component,ui_page`; a pack may declare more).
        #[arg(long, value_delimiter = ',')]
        staling_types: Option<Vec<String>>,
        /// Exit with an error unless every gate passed.
        #[arg(long)]
        strict: bool,
    },
    /// EXECUTE the work order's TEST-CHECK and SQL-CHECK acceptance criteria, as `ds work-order
    /// verify` does: TEST-CHECKs run as commands in the project root (a bare target under
    /// `--python -m pytest`), SQL-CHECKs run on a read-only connection to this database. With
    /// `--gate`, print that close gate's verdict instead of the raw results. Writes nothing and
    /// emits no event; the exit code is 0 whatever the verdict (it is in the output).
    RunChecks {
        #[command(flatten)]
        db: DbPath,
        work_order_id: String,
        /// Where TEST-CHECKs run (the work order's project root; Python resolves it from the
        /// project record, here it is named). Default: the current directory.
        #[arg(long)]
        project_root: Option<PathBuf>,
        /// The interpreter a bare pytest node id runs under.
        #[arg(long, env = "DS_PYTHON", default_value = "python3")]
        python: String,
        /// Seconds a TEST-CHECK may run before its process tree is killed.
        #[arg(long, default_value_t = 300)]
        timeout: u64,
        /// Print one gate's verdict instead of the results.
        #[arg(long, value_parser = ["executable_ac", "all_tests_pass"])]
        gate: Option<String>,
    },
    /// The tasks that are neither complete nor cancelled (the `tasks_done` gate). Read-only.
    TasksDone {
        #[command(flatten)]
        db: DbPath,
        work_order_id: String,
    },
    /// Artifacts and provenance envelopes stored on a work order.
    #[command(subcommand)]
    Artifact(Artifact),
    /// `ds work-order start`: write the context artifact and the delivery boundary, emit
    /// `work_order.started`, move the work order to in_progress. Prints what Python prints.
    /// Refused, with nothing written: `--checkout` and a run from another checkout of the
    /// registered repository (bound start), a work order type that is not a built-in, and a
    /// locked design brief with a design system.
    Start {
        #[command(flatten)]
        door: DoorArgs,
        work_order_id: String,
        /// Warn about, and refuse on, earlier work orders in the milestone that are not closed.
        #[arg(long)]
        in_sequence: bool,
        /// Record why a work order that breaks a structural invariant is right as it is.
        #[arg(long)]
        accept_structure: Option<String>,
        /// Bind the work order to another checkout of the repository (not ported).
        #[arg(long)]
        checkout: Option<PathBuf>,
    },
    /// `ds work-order create`: emit `work_order.created` and project it. Prints what Python
    /// prints. Refused, with nothing written: a work order type that is not a built-in.
    Create {
        #[command(flatten)]
        door: DoorArgs,
        project_id: String,
        #[arg(long = "milestone")]
        milestone_id: String,
        #[arg(long)]
        title: String,
        /// The prompt for the tasks under this work order (at least 60 characters).
        #[arg(long)]
        description: String,
        #[arg(long = "type", default_value = "infrastructure")]
        work_order_type: String,
        #[arg(long, default_value = "normal", value_parser = ["blocker", "defect", "normal", "backlog"])]
        priority: String,
        #[arg(long)]
        originating_symptom: Option<String>,
        /// Comma-separated paths this work order owns.
        #[arg(long)]
        module_boundary: String,
    },
    /// `ds work-order add-task`: admit (criterion, boundary, duplicate), then emit `task.created`
    /// and project it. Refused, with nothing written: `--scaffold-test`.
    AddTask {
        #[command(flatten)]
        door: DoorArgs,
        work_order_id: String,
        #[arg(long)]
        title: String,
        #[arg(long, default_value = "")]
        description: String,
        /// Executable AC: TEST-CHECK / SQL-CHECK plus what to run.
        #[arg(long = "acceptance")]
        acceptance_criteria: Option<String>,
        /// Why this task carries no executable criterion (20+ characters).
        #[arg(long)]
        why: Option<String>,
        #[arg(long = "scaffold-test")]
        scaffold_test: Option<String>,
        /// Only needed when the work order is not yet projected.
        #[arg(long = "project")]
        project_id: Option<String>,
    },
    /// `ds work-order close`: evaluate every close gate, write `closed`, emit `work_order.closed`,
    /// name the next work order or the finished milestone. Prints what Python prints.
    /// Refused, with nothing written: `--force`, `--owner-answer`, `--skip-verify`,
    /// `--accept-structure`, `--message`, a work order bound to a checkout, a type that is not a
    /// built-in, and a work order with no stored review verdict (run `ds work-order verify`).
    Close {
        #[command(flatten)]
        door: DoorArgs,
        work_order_id: String,
        /// Where the `.planning` fallback copies of artifacts live (default: `./.planning`).
        #[arg(long)]
        planning_root: Option<PathBuf>,
        /// The interpreter a bare pytest node id runs under.
        #[arg(long, env = "DS_PYTHON", default_value = "python3")]
        python: String,
        /// Seconds a TEST-CHECK may run before its process tree is killed.
        #[arg(long, default_value_t = 300)]
        timeout: u64,
        /// Waive gates (not ported).
        #[arg(long)]
        force: bool,
        /// Waive the independent review (not ported).
        #[arg(long)]
        skip_verify: bool,
        /// The owner's answer to a force challenge (not ported).
        #[arg(long)]
        owner_answer: Option<String>,
        /// Record why a structural invariant is accepted (not ported).
        #[arg(long)]
        accept_structure: Option<String>,
        /// Close on an operator message (not ported).
        #[arg(long)]
        message: Option<String>,
    },
    /// `ds work-order task-start`: mark a task in_progress and emit `task.started`.
    TaskStart {
        #[command(flatten)]
        door: DoorArgs,
        work_order_id: String,
        task_id: String,
    },
    /// `ds work-order task-done`: emit `task.completed`, project it, record the commits the work
    /// order owns and, when it was the last task, where the work finished.
    TaskDone {
        #[command(flatten)]
        door: DoorArgs,
        work_order_id: String,
        task_id: String,
    },
}

/// What every lifecycle door needs: where the authority and its spool are, and where the work is.
#[derive(Args)]
struct DoorArgs {
    /// The SQLite authority. Never defaults: a door writes.
    #[arg(long)]
    db: PathBuf,
    /// The event spool (default: `events` beside the database's `state` directory).
    #[arg(long, env = "DS_SPOOL_ROOT")]
    spool_root: Option<PathBuf>,
    /// The Dream Studio source root (default: the current directory).
    #[arg(long)]
    source_root: Option<PathBuf>,
}

impl DoorArgs {
    fn env(&self) -> ds_doors::Env {
        let spool = self.spool_root.clone().unwrap_or_else(|| {
            self.db
                .parent()
                .and_then(Path::parent)
                .unwrap_or(Path::new("."))
                .join("events")
        });
        ds_doors::Env::live(self.db.clone(), spool)
    }

    fn source_root(&self) -> PathBuf {
        self.source_root
            .clone()
            .unwrap_or_else(|| std::env::current_dir().unwrap_or_default())
    }
}

#[derive(Subcommand)]
enum Usage {
    /// `ds usage record`: price one turn that reported its own token counts, write a
    /// `token.consumed` event under the report token and ingest it. Exit 2 with the sentence
    /// Python gives for a report it rejects. Refused, with nothing written: a report token that
    /// is not a plain file name, a count above i64::MAX, an authority that does not exist.
    Record {
        #[command(flatten)]
        door: DoorArgs,
        #[arg(long)]
        provider: String,
        #[arg(long)]
        model: String,
        #[arg(long = "session")]
        session_id: String,
        #[arg(long)]
        report_token: String,
        #[arg(long = "input", allow_hyphen_values = true)]
        input_tokens: i64,
        #[arg(long = "output", allow_hyphen_values = true)]
        output_tokens: i64,
        #[arg(long = "cache-write", default_value_t = 0, allow_hyphen_values = true)]
        cache_write: i64,
        #[arg(long = "cache-read", default_value_t = 0, allow_hyphen_values = true)]
        cache_read: i64,
        #[arg(long = "project")]
        project_id: Option<String>,
    },
}

#[derive(Subcommand)]
enum Gate {
    /// `ds gate record`: count one turn's gate decisions, write a `session.gate.summary` event
    /// under the report token and ingest it. Exit 2 with Python's sentence for a report it
    /// rejects. Refused, with nothing written: the same as `usage record`, and a decision text
    /// Python's parser would fail on in a way that is not a `JSONDecodeError`.
    Record {
        #[command(flatten)]
        door: DoorArgs,
        #[arg(long = "session")]
        session_id: String,
        #[arg(long)]
        report_token: String,
        /// JSON list of tool, argument_shape, decision and owner_confirmed.
        #[arg(long, allow_hyphen_values = true)]
        decisions: String,
        #[arg(long)]
        profile: Option<String>,
        #[arg(long = "project")]
        project_id: Option<String>,
    },
}

/// Print what a one-line door ended with and ask for the exit code Python returns.
fn print_outcome(outcome: ds_doors::usage::Outcome) -> Out {
    use ds_doors::usage::Outcome;
    let code = match outcome {
        Outcome::Recorded(text) => {
            println!("{text}");
            0
        }
        Outcome::Rejected(msg) => {
            eprintln!("{msg}");
            2
        }
    };
    DOOR_EXIT.store(code, std::sync::atomic::Ordering::Relaxed);
    Ok(Value::Null)
}

fn usage(cmd: Usage) -> Out {
    match cmd {
        Usage::Record {
            door,
            provider,
            model,
            session_id,
            report_token,
            input_tokens,
            output_tokens,
            cache_write,
            cache_read,
            project_id,
        } => {
            let report = ds_doors::usage::UsageReport {
                provider: &provider,
                model: &model,
                session_id: &session_id,
                report_token: &report_token,
                input_tokens,
                output_tokens,
                cache_creation_tokens: cache_write,
                cache_read_tokens: cache_read,
                project_id: project_id.as_deref(),
            };
            let outcome =
                ds_doors::usage::record(&door.env(), &report).map_err(|e| e.to_string())?;
            print_outcome(outcome)
        }
    }
}

fn gate(cmd: Gate) -> Out {
    match cmd {
        Gate::Record {
            door,
            session_id,
            report_token,
            decisions,
            profile,
            project_id,
        } => {
            let report = ds_doors::gate::GateReport {
                session_id: &session_id,
                report_token: &report_token,
                decisions: &decisions,
                profile: profile.as_deref(),
                project_id: project_id.as_deref(),
            };
            let outcome =
                ds_doors::gate::record(&door.env(), &report).map_err(|e| e.to_string())?;
            print_outcome(outcome)
        }
    }
}

/// The exit code a door that printed its own documents asks for (read by `main`).
static DOOR_EXIT: std::sync::atomic::AtomicU8 = std::sync::atomic::AtomicU8::new(0);

/// Print the documents a door produced the way Python's `print(json.dumps(doc, indent=2))` does
/// and ask for the exit code Python returns.
fn print_door(docs: &[Value], ok: bool) -> Out {
    for doc in docs {
        match doc {
            // A block of text the command prints between its documents.
            Value::String(text) => println!("{text}"),
            doc => println!("{}", ds_doors::render(doc)),
        }
    }
    DOOR_EXIT.store(u8::from(!ok), std::sync::atomic::Ordering::Relaxed);
    Ok(Value::Null)
}

#[derive(Subcommand)]
enum Artifact {
    /// Read one artifact: its content and, when it was written with provenance, the envelope.
    Get {
        #[command(flatten)]
        db: DbPath,
        work_order_id: String,
        kind: String,
        #[arg(long, default_value = "")]
        key: String,
    },
    /// Every instance of a kind on a work order, by instance key.
    List {
        #[command(flatten)]
        db: DbPath,
        work_order_id: String,
        kind: String,
    },
    /// Upsert an artifact; with `--generator` the content is stored inside a provenance envelope.
    Set {
        #[command(flatten)]
        db: DbPath,
        work_order_id: String,
        kind: String,
        /// The artifact text (or `--file`).
        #[arg(long, conflicts_with = "file", required_unless_present = "file")]
        content: Option<String>,
        #[arg(long)]
        file: Option<PathBuf>,
        #[arg(long, default_value = "")]
        key: String,
        /// Who produced it; stores the envelope.
        #[arg(long)]
        generator: Option<String>,
        /// The repository HEAD the artifact was produced against, for the envelope.
        #[arg(long, requires = "generator")]
        commit: Option<String>,
    },
}

#[derive(Subcommand)]
enum Projections {
    /// The projections the engine knows, with what each consumes and writes.
    List,
    /// Process due retries and new events, for one projection or all.
    Run {
        #[command(flatten)]
        db: DbPath,
        #[arg(long)]
        projection: Option<String>,
    },
    /// Clear a projection's tables and replay every event it consumes.
    Rebuild {
        #[command(flatten)]
        db: DbPath,
        #[arg(long, conflicts_with = "all", required_unless_present = "all")]
        projection: Option<String>,
        #[arg(long)]
        all: bool,
    },
}

type Out = Result<Value, String>;

fn read_json(file: Option<&Path>) -> Result<Value, String> {
    let mut text = String::new();
    match file {
        Some(path) => {
            text = std::fs::read_to_string(path).map_err(|e| format!("{}: {e}", path.display()))?
        }
        None => {
            std::io::stdin()
                .read_to_string(&mut text)
                .map_err(|e| e.to_string())?;
        }
    }
    serde_json::from_str(&text).map_err(|e| e.to_string())
}

fn read_only(db: &Path) -> Result<Connection, String> {
    Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).map_err(|e| e.to_string())
}

/// A read-write connection with foreign keys on, as the Python engine's connections are.
fn read_write(db: &Path) -> Result<Connection, String> {
    let conn = Connection::open_with_flags(
        db,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_URI,
    )
    .map_err(|e| e.to_string())?;
    conn.pragma_update(None, "foreign_keys", "ON")
        .map_err(|e| e.to_string())?;
    conn.busy_timeout(std::time::Duration::from_secs(30))
        .map_err(|e| e.to_string())?;
    Ok(conn)
}

fn results_json(results: &[ds_projections::ProjectionResult]) -> Value {
    json!(results
        .iter()
        .map(|r| json!({
            "projection": r.projection_name,
            "events_processed": r.events_processed,
            "rows_written": r.rows_written,
            "errors": r.errors,
        }))
        .collect::<Vec<_>>())
}

/// The paths the installed authority lives at, from the environment the way Python resolves it:
/// `DREAM_STUDIO_DB_PATH`, `$DREAM_STUDIO_HOME/state/studio.db` and `~/.dream-studio/state/studio.db`.
fn live_authority_paths() -> Vec<PathBuf> {
    let var = |name: &str| std::env::var_os(name).filter(|v| !v.is_empty());
    let mut paths = Vec::new();
    if let Some(db) = var("DREAM_STUDIO_DB_PATH") {
        paths.push(PathBuf::from(db));
    }
    if let Some(home) = var("DREAM_STUDIO_HOME") {
        paths.push(PathBuf::from(home).join("state").join("studio.db"));
    }
    if let Some(user) = var("USERPROFILE").or_else(|| var("HOME")) {
        paths.push(PathBuf::from(user).join(".dream-studio/state/studio.db"));
    }
    paths
}

fn db_rollback(
    db: &Path,
    migrations: &Path,
    to: Option<i64>,
    steps: Option<usize>,
    confirmed: bool,
) -> Out {
    if !db.is_file() {
        return Err(format!(
            "{}: no such database file (a rollback never creates one)",
            db.display()
        ));
    }
    let canonical = db
        .canonicalize()
        .map_err(|e| format!("{}: {e}", db.display()))?;
    if live_authority_paths()
        .iter()
        .filter_map(|p| p.canonicalize().ok())
        .any(|p| p == canonical)
    {
        return Err(format!(
            "{}: this is the installed authority; refusing to roll back a live database \
             (roll back a copy, or restore a backup)",
            db.display()
        ));
    }
    let mut wal = canonical.clone().into_os_string();
    wal.push("-wal");
    if std::fs::metadata(&wal)
        .map(|m| m.len() > 0)
        .unwrap_or(false)
    {
        return Err(format!(
            "{}: a write-ahead log is present, so another process may have the database open; \
             refusing to roll it back",
            db.display()
        ));
    }

    // Open without creating, and read before changing: the plan is the same check the run makes.
    let conn = Connection::open_with_flags(
        &canonical,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_URI,
    )
    .map_err(|e| e.to_string())?;
    conn.busy_timeout(std::time::Duration::from_secs(2))
        .map_err(|e| e.to_string())?;
    conn.pragma_update(None, "foreign_keys", "ON")
        .map_err(|e| e.to_string())?;
    let current = ds_store::applied_schema_version(&conn);
    let target = match (to, steps) {
        (Some(to), _) => to,
        (None, Some(n)) => ds_store::target_for_steps(&conn, n).map_err(|e| e.to_string())?,
        (None, None) => unreachable!("clap requires --to or --steps"),
    };
    let plan = ds_store::plan_rollback(&conn, migrations, target).map_err(|e| e.to_string())?;
    if !confirmed {
        let versions: Vec<i64> = plan.iter().map(|m| m.version).collect();
        return Err(format!(
            "{}: at v{current}; this would revert versions {versions:?} and leave v{target}. \
             Nothing was changed: pass --confirm-schema-rollback to do it",
            db.display()
        ));
    }
    let report = ds_store::rollback_to(&conn, migrations, target).map_err(|e| e.to_string())?;
    Ok(json!(report))
}

fn db(cmd: Db) -> Out {
    match cmd {
        Db::Migrate {
            db,
            migrations,
            target,
        } => {
            let version = ds_store::bootstrap_database(&db.db, &migrations, target)
                .map_err(|e| e.to_string())?;
            Ok(json!({ "schema_version": version }))
        }
        Db::Rollback {
            db,
            migrations,
            to,
            steps,
            confirm_schema_rollback,
        } => db_rollback(&db.db, &migrations, to, steps, confirm_schema_rollback),
        Db::SchemaVersion(db) => Ok(json!({
            "schema_version": ds_store::applied_schema_version(&read_only(&db.db)?)
        })),
        Db::SchemaDump(db) => {
            let conn = read_only(&db.db)?;
            let objects = ds_store::schema_dump(&conn).map_err(|e| e.to_string())?;
            Ok(json!({
                "schema_version": ds_store::applied_schema_version(&conn),
                "objects": objects,
            }))
        }
    }
}

fn events(cmd: Events) -> Out {
    match cmd {
        Events::Write { db, event } => {
            let envelope = read_json(event.as_deref())?;
            let out =
                ds_events::write_dual_canonical(&envelope, &db.db).map_err(|e| e.to_string())?;
            Ok(json!({
                "business_inserted": out.business_inserted,
                "ai_inserted": out.ai_inserted,
                "raw_only": out.raw_only,
            }))
        }
        Events::Submit {
            db,
            event,
            taxonomy,
            schema,
            no_failure_events,
        } => {
            let envelope = read_json(event.as_deref())?;
            let validator = ds_events::validator::Validator::load(&taxonomy, &schema)
                .map_err(|e| e.to_string())?;
            let store = ds_events::EventStore::new(&db.db, validator, !no_failure_events);
            let written = store.write_event(&envelope).map_err(|e| e.to_string())?;
            Ok(json!({ "written": written }))
        }
        Events::Query {
            db,
            event_type,
            start,
            end,
            limit,
            trace,
        } => {
            let mut query = ds_events::EventQuery {
                event_type,
                start_time: start,
                end_time: end,
                limit,
                ..Default::default()
            };
            for kv in trace {
                let (k, v) = kv
                    .split_once('=')
                    .ok_or_else(|| format!("--trace wants KEY=VALUE, got {kv:?}"))?;
                query.trace_filter.push((k.to_string(), Value::from(v)));
            }
            let found =
                ds_events::query_events(&read_only(&db.db)?, &query).map_err(|e| e.to_string())?;
            serde_json::to_value(found).map_err(|e| e.to_string())
        }
    }
}

fn pyjson_value(v: &ds_authority::pyjson::PyJson) -> Value {
    use ds_authority::pyjson::PyJson;
    match v {
        PyJson::Null => Value::Null,
        PyJson::Bool(b) => json!(b),
        PyJson::Int(d) => d
            .parse::<serde_json::Number>()
            .map(Value::Number)
            .unwrap_or_else(|_| json!(d)),
        PyJson::Float(f) => json!(f),
        PyJson::Str(s) => json!(s),
        PyJson::List(items) => Value::Array(items.iter().map(pyjson_value).collect()),
        PyJson::Dict(items) => Value::Object(
            items
                .iter()
                .map(|(k, v)| (k.clone(), pyjson_value(v)))
                .collect(),
        ),
    }
}

fn work_order(cmd: WorkOrder) -> Out {
    match cmd {
        WorkOrder::Gates {
            db,
            work_order_id,
            staling_types,
            strict,
        } => {
            let mut opts = ds_authority::close_gates::PreviewOptions::default();
            if let Some(types) = staling_types {
                opts.staling_types = types;
            }
            let preview = ds_authority::close_gates::preview_close_gates(
                &read_only(&db.db)?,
                &work_order_id,
                &opts,
            )
            .map_err(|e| e.to_string())?;
            if strict && preview["gates_pass"] != json!(true) {
                return Err(format!(
                    "work order {work_order_id} is not closable by the previewed gates: {preview}"
                ));
            }
            Ok(preview)
        }
        WorkOrder::RunChecks {
            db,
            work_order_id,
            project_root,
            python,
            timeout,
            gate,
        } => run_checks(
            &db.db,
            &work_order_id,
            project_root.as_deref(),
            ds_checks::Options {
                python,
                timeout: std::time::Duration::from_secs(timeout),
            },
            gate.as_deref(),
        ),
        WorkOrder::TasksDone { db, work_order_id } => {
            let failures =
                ds_authority::close_gates::check_tasks_done(&read_only(&db.db)?, &work_order_id)
                    .map_err(|e| e.to_string())?;
            Ok(json!({ "work_order_id": work_order_id, "failures": failures }))
        }
        WorkOrder::Artifact(cmd) => artifact(cmd),
        WorkOrder::Start {
            door,
            work_order_id,
            in_sequence,
            accept_structure,
            checkout,
        } => {
            let env = door.env();
            let source_root = door.source_root();
            let cwd = std::env::current_dir().map_err(|e| e.to_string())?;
            let opts = ds_doors::start::Options {
                source_root: &source_root,
                cwd: &cwd,
                in_sequence,
                accept_structure: accept_structure.as_deref(),
                checkout: checkout.as_deref(),
                actor: None,
            };
            let (doc, notes) = ds_doors::start::start_work_order(&env, &work_order_id, &opts)
                .map_err(|e| e.to_string())?;
            for line in &notes.stderr {
                eprintln!("{line}");
            }
            print_door(std::slice::from_ref(&doc), ds_doors::is_ok(&doc))
        }
        WorkOrder::Create {
            door,
            project_id,
            milestone_id,
            title,
            description,
            work_order_type,
            priority,
            originating_symptom,
            module_boundary,
        } => {
            let w = ds_doors::create::NewWorkOrder {
                project_id: &project_id,
                milestone_id: Some(&milestone_id),
                title: &title,
                description: &description,
                work_order_type: Some(&work_order_type),
                priority: &priority,
                originating_symptom: originating_symptom.as_deref(),
                module_boundary: Some(&module_boundary),
                actor: None,
            };
            let (docs, code) =
                ds_doors::create::create_command(&door.env(), &w).map_err(|e| e.to_string())?;
            print_door(&docs, code == 0)
        }
        WorkOrder::AddTask {
            door,
            work_order_id,
            title,
            description,
            acceptance_criteria,
            why,
            scaffold_test,
            project_id,
        } => {
            if scaffold_test.is_some() {
                return Err(
                    "not ported: --scaffold-test writes a test file; run the Python `ds`".into(),
                );
            }
            let source_root = door.source_root();
            let a = ds_doors::create::AddTask {
                work_order_id: &work_order_id,
                title: &title,
                description: &description,
                acceptance_criteria: acceptance_criteria.as_deref(),
                why: why.as_deref(),
                project_id: project_id.as_deref(),
                source_root: &source_root,
                actor: None,
            };
            let (docs, code) =
                ds_doors::create::add_task_command(&door.env(), &a).map_err(|e| e.to_string())?;
            print_door(&docs, code == 0)
        }
        WorkOrder::Close {
            door,
            work_order_id,
            planning_root,
            python,
            timeout,
            force,
            skip_verify,
            owner_answer,
            accept_structure,
            message,
        } => {
            let env = door.env();
            let source_root = door.source_root();
            let checks = ds_checks::Options {
                python,
                timeout: std::time::Duration::from_secs(timeout),
            };
            let runner = ds_checks::main_ci::RealRunner;
            let opts = ds_doors::close::Options {
                source_root: &source_root,
                planning_root: planning_root.as_deref(),
                unported: ds_doors::close::Unported {
                    force,
                    skip_verify,
                    owner_answer: owner_answer.as_deref(),
                    accept_structure: accept_structure.as_deref(),
                    operator_message: message.as_deref(),
                },
                runner: &runner,
                checks: &checks,
                actor: None,
                certify_on_authored_checks: false,
            };
            let closed = ds_doors::close::close_work_order(&env, &work_order_id, &opts)
                .map_err(|e| e.to_string())?;
            for line in &closed.stderr_before {
                eprintln!("{line}");
            }
            let ok = ds_doors::is_ok(&closed.doc);
            let out = print_door(std::slice::from_ref(&closed.doc), ok);
            if ok {
                for line in &closed.stderr_after {
                    eprintln!("{line}");
                }
            }
            out
        }
        WorkOrder::TaskStart {
            door,
            work_order_id,
            task_id,
        } => {
            let doc = ds_doors::tasks::start_task(&door.env(), &work_order_id, &task_id, None)
                .map_err(|e| e.to_string())?;
            print_door(std::slice::from_ref(&doc), ds_doors::is_ok(&doc))
        }
        WorkOrder::TaskDone {
            door,
            work_order_id,
            task_id,
        } => {
            let doc = ds_doors::tasks::mark_task_done(&door.env(), &work_order_id, &task_id, None)
                .map_err(|e| e.to_string())?;
            let ok = ds_doors::is_ok(&doc);
            let docs =
                ds_doors::tasks::task_done_documents(doc, &work_order_id, &door.source_root());
            print_door(&docs, ok)
        }
    }
}

fn run_checks(
    db: &Path,
    work_order_id: &str,
    project_root: Option<&Path>,
    opts: ds_checks::Options,
    gate: Option<&str>,
) -> Out {
    let conn = read_only(db)?;
    let wo = work_order_id;
    match gate {
        Some("executable_ac") => {
            let out = ds_checks::executable_ac(&conn, wo, db, project_root, &opts)
                .map_err(|e| e.to_string())?;
            Ok(json!({
                "work_order_id": wo,
                "gate": "executable_ac",
                "passed": out.failures.is_empty(),
                "failures": out.failures,
                "test_checks_executed": out.test_checks_executed,
            }))
        }
        Some(_) => {
            let (passed, reason) = ds_checks::all_tests_pass(&conn, wo, db, project_root, &opts)
                .map_err(|e| e.to_string())?;
            Ok(json!({
                "work_order_id": wo,
                "gate": "all_tests_pass",
                "passed": passed,
                "reason": reason,
            }))
        }
        None => {
            let tasks =
                ds_authority::close_gates::read_wo_tasks(&conn, wo).map_err(|e| e.to_string())?;
            let results = ds_checks::run_executable_checks(&tasks, db, project_root, &opts);
            Ok(json!({
                "work_order_id": wo,
                "checks": ds_checks::results_json(&results),
            }))
        }
    }
}

fn artifact(cmd: Artifact) -> Out {
    use ds_authority::artifacts;
    match cmd {
        Artifact::Get {
            db,
            work_order_id,
            kind,
            key,
        } => {
            let (content, envelope) = artifacts::get_wo_artifact_envelope(
                &read_only(&db.db)?,
                &work_order_id,
                &kind,
                &key,
            )
            .map_err(|e| e.to_string())?;
            Ok(json!({
                "content": content,
                "envelope": envelope.as_ref().map(pyjson_value),
            }))
        }
        Artifact::List {
            db,
            work_order_id,
            kind,
        } => {
            let rows = artifacts::list_wo_artifacts(&read_only(&db.db)?, &work_order_id, &kind)
                .map_err(|e| e.to_string())?;
            Ok(json!(rows
                .iter()
                .map(|(key, content)| json!({"instance_key": key, "content": content}))
                .collect::<Vec<_>>()))
        }
        Artifact::Set {
            db,
            work_order_id,
            kind,
            content,
            file,
            key,
            generator,
            commit,
        } => {
            let content = match (content, file) {
                (Some(c), _) => c,
                (None, Some(f)) => {
                    std::fs::read_to_string(&f).map_err(|e| format!("{}: {e}", f.display()))?
                }
                (None, None) => return Err("give --content or --file".into()),
            };
            let now = ds_events::writer::utc_isoformat_now();
            let provenance = generator.as_deref().map(|g| artifacts::Provenance {
                generator: g,
                head_commit_sha: commit.as_deref(),
                created_at: &now,
            });
            let stored = artifacts::set_wo_artifact(
                &read_write(&db.db)?,
                &work_order_id,
                &kind,
                &content,
                &key,
                &now,
                provenance.as_ref(),
            )
            .map_err(|e| e.to_string())?;
            Ok(json!({ "stored": stored }))
        }
    }
}

fn spool(cmd: Spool) -> Out {
    match cmd {
        Spool::Write { root, file } => {
            let envelope = read_json(file.as_deref())?;
            let dest = ds_spool::write_event(&envelope, &root).map_err(|e| e.to_string())?;
            Ok(json!({ "written": dest.display().to_string() }))
        }
        Spool::Ingest { root, db } => {
            let r = ds_spool::ingest_pending(&root, &db.db).map_err(|e| e.to_string())?;
            Ok(json!({
                "processed": r.processed,
                "failed": r.failed,
                "skipped": r.skipped,
                "lock_error": r.lock_error,
            }))
        }
    }
}

fn projections(cmd: Projections) -> Out {
    match cmd {
        Projections::List => Ok(json!(ds_projections::builtin()
            .iter()
            .map(|p| json!({
                "name": p.name,
                "consumes": p.consumed_event_types,
                "writes": p.target_tables,
                "max_retries": p.retry_policy.max_retries,
            }))
            .collect::<Vec<_>>())),
        Projections::Run { db, projection } => {
            let conn = read_write(&db.db)?;
            let engine = ds_projections::Engine::new(&conn, ds_projections::builtin())
                .map_err(|e| e.to_string())?;
            let results = engine
                .run_cycle(projection.as_deref())
                .map_err(|e| e.to_string())?;
            Ok(results_json(&results))
        }
        Projections::Rebuild {
            db,
            projection,
            all,
        } => {
            let conn = read_write(&db.db)?;
            let engine = ds_projections::Engine::new(&conn, ds_projections::builtin())
                .map_err(|e| e.to_string())?;
            let results = if all {
                engine.rebuild_all().map_err(|e| e.to_string())?
            } else {
                vec![engine
                    .rebuild(projection.as_deref().unwrap_or_default())
                    .map_err(|e| e.to_string())?]
            };
            Ok(results_json(&results))
        }
    }
}

fn functions_of(file: &Path, label: &str) -> Result<Vec<ds_native::ast::Function>, String> {
    let lang = ds_native::ast::Lang::from_path(file)
        .ok_or_else(|| format!("{}: not a supported source file", file.display()))?;
    let source = std::fs::read_to_string(file).map_err(|e| format!("{}: {e}", file.display()))?;
    ds_native::ast::extract_functions(lang, &source, label)
        .map_err(|e| format!("{}: {e}", file.display()))
}

fn function_json(f: &ds_native::ast::Function) -> Value {
    json!({
        "path": f.path, "qualname": f.qualname,
        "start_line": f.start_line, "end_line": f.end_line, "params": f.params,
        "full_hash": f.full_hash, "body_hash": f.body_hash, "fingerprint": f.fingerprint,
        "nodes": f.nodes, "grams": f.grams,
    })
}

fn ast(cmd: Ast) -> Out {
    use std::collections::BTreeMap;
    match cmd {
        Ast::Functions { file } => {
            let label = file.display().to_string();
            let found = functions_of(&file, &label)?;
            Ok(Value::Array(found.iter().map(function_json).collect()))
        }
        Ast::Diff { before, after } => {
            // Both versions are the same file at two times: they share the name that is reported.
            let label = after.display().to_string();
            let key = |fs: Vec<ds_native::ast::Function>| {
                BTreeMap::from([(
                    label.clone(),
                    fs.into_iter()
                        .map(|f| (f.qualname.clone(), f))
                        .collect::<BTreeMap<_, _>>(),
                )])
            };
            let old = key(functions_of(&before, &label)?);
            let new = key(functions_of(&after, &label)?);
            let set = ds_native::ast::diff_functions(&old, &new);
            let list = |v: &[ds_native::ast::Function]| {
                Value::Array(v.iter().map(function_json).collect())
            };
            Ok(json!({
                "added": list(&set.added),
                "removed": list(&set.removed),
                "changed": set.changed.iter().map(|c| json!({
                    "before": function_json(&c.before),
                    "after": function_json(&c.after),
                    "docs_only": c.docs_only,
                })).collect::<Vec<_>>(),
                "renamed": set.renamed.iter().map(|r| json!({
                    "before": function_json(&r.before),
                    "after": function_json(&r.after),
                })).collect::<Vec<_>>(),
            }))
        }
    }
}

/// `ds-rs contain`: the verified-run harness's bounded run, in Rust (see `core/verified_runs/proc.py`).
fn contain(output: &Path) -> Out {
    let spec = read_json(None)?;
    let argv: Vec<String> = spec["argv"]
        .as_array()
        .ok_or("the spec has no \"argv\" list")?
        .iter()
        .map(|a| {
            a.as_str()
                .map(String::from)
                .ok_or("\"argv\" holds a non-string")
        })
        .collect::<Result<_, _>>()?;
    let (program, args) = argv.split_first().ok_or("\"argv\" is empty")?;
    let mut command = std::process::Command::new(program);
    command.args(args);
    if let Some(cwd) = spec["cwd"].as_str() {
        command.current_dir(cwd);
    }
    if let Some(env) = spec["env"].as_object() {
        command.env_clear();
        for (k, v) in env {
            command.env(k, v.as_str().ok_or("\"env\" holds a non-string value")?);
        }
    }
    let timeout = spec["timeout_s"].as_f64().unwrap_or(60.0);
    if !timeout.is_finite() || timeout < 0.0 {
        return Err(format!("\"timeout_s\" is not a duration: {timeout}"));
    }
    let limits = ds_native::contain::Limits {
        timeout: std::time::Duration::from_secs_f64(timeout),
        memory_bytes: spec["memory_bytes"].as_u64(),
        max_output_bytes: usize::MAX,
    };
    let outcome = ds_native::contain::run_merged(command, &limits).map_err(|e| e.to_string())?;
    // The command has run: a file that cannot be written is reported in the answer, not as a failure
    // to run, so the caller never starts the command a second time.
    let written = std::fs::write(output, &outcome.stdout);
    Ok(json!({
        "exit_code": outcome.exit_code,
        "signal": outcome.signal,
        "timed_out": outcome.timed_out,
        "elapsed_s": outcome.elapsed.as_secs_f64(),
        "output_bytes": outcome.stdout.len(),
        "output_error": written.err().map(|e| format!("{}: {e}", output.display())),
    }))
}

fn egress(
    allow: Vec<String>,
    ports: Vec<u16>,
    trace: Option<PathBuf>,
    allow_private: bool,
    bind: std::net::IpAddr,
) -> Out {
    let mut config = ds_native::egress::Config {
        bind,
        allow,
        allow_private,
        trace,
        ..Default::default()
    };
    if !ports.is_empty() {
        config.ports = ports;
    }
    let proxy = ds_native::egress::Proxy::start(config).map_err(|e| e.to_string())?;
    let addr = proxy.addr();
    println!(
        "{}",
        json!({ "addr": addr.to_string(), "port": addr.port() })
    );
    std::io::Write::flush(&mut std::io::stdout()).map_err(|e| e.to_string())?;
    // The owner stops the proxy by closing our standard input (or by dying, which closes it).
    let _ = std::io::copy(&mut std::io::stdin(), &mut std::io::sink());
    drop(proxy);
    Ok(Value::Null)
}

/// `ds-rs ds ...`: the Python `ds` surface (see `compat.rs`). Handled before clap, whose usage
/// errors (exit 2) and `--help` must never stand in for "run Python".
fn ds_surface(args: &[String]) -> ExitCode {
    use std::io::Write;
    if args == ["--routes"] {
        let routes: Vec<_> = compat::all_routes().iter().map(|r| json!(r)).collect();
        println!("{}", json!(routes));
        return ExitCode::SUCCESS;
    }
    if args == ["--prefix-routes"] {
        let routes: Vec<_> = ds_cmds::ROUTES.iter().map(|r| json!(r)).collect();
        println!("{}", json!(routes));
        return ExitCode::SUCCESS;
    }
    if args == ["--verb-routes"] {
        let routes: Vec<_> = compat::VERB_ROUTES.iter().map(|r| json!(r)).collect();
        println!("{}", json!(routes));
        return ExitCode::SUCCESS;
    }
    let env = compat::Env {
        var: &|name| std::env::var(name).ok(),
        cwd: std::env::current_dir().unwrap_or_default(),
    };
    match compat::run(args, &env) {
        None => ExitCode::from(compat::NOT_ROUTED),
        Some(out) => {
            let mut stdout = std::io::stdout();
            let mut stderr = std::io::stderr();
            let wrote = stdout
                .write_all(out.stdout.as_bytes())
                .and_then(|()| stdout.flush())
                .and_then(|()| stderr.write_all(out.stderr.as_bytes()))
                .and_then(|()| stderr.flush());
            ExitCode::from(if wrote.is_err() { 1 } else { out.code })
        }
    }
}

fn main() -> ExitCode {
    let argv: Option<Vec<String>> = std::env::args_os()
        .skip(1)
        .map(|a| a.into_string().ok())
        .collect();
    match argv.as_deref() {
        Some([first, rest @ ..]) if first == "ds" => return ds_surface(rest),
        None if std::env::args_os().nth(1).is_some_and(|a| a == "ds") => {
            // A non-Unicode argument: nothing here can answer it identically.
            return ExitCode::from(compat::NOT_ROUTED);
        }
        _ => {}
    }
    let out = match Cli::parse().command {
        Command::Db(c) => db(c),
        Command::Events(c) => events(c),
        Command::Spool(c) => spool(c),
        Command::Projections(c) => projections(c),
        Command::WorkOrder(c) => work_order(c),
        Command::Usage(c) => usage(c),
        Command::Gate(c) => gate(c),
        Command::Ast(c) => ast(c),
        Command::Egress {
            allow,
            ports,
            trace,
            allow_private,
            bind,
        } => egress(allow, ports, trace, allow_private, bind),
        Command::Contain { output } => contain(&output),
        Command::Context {
            root,
            file,
            symbol,
            cache,
            max_source_lines,
            max_callers,
            max_callees,
            max_definitions,
        } => ds_native::context::context_packet(
            &root,
            &file,
            &symbol,
            ds_native::context::Limits {
                max_source_lines,
                max_callers,
                max_callees,
                max_definitions,
            },
            cache.as_deref(),
        )
        .map(|p| p.to_value())
        .map_err(|e| e.to_string()),
        Command::RepoMap { root, cache } => ds_native::repo_map::repo_map(&root, cache.as_deref())
            .map(|m| m.to_value())
            .map_err(|e| format!("{}: {e}", root.display())),
    };
    match out {
        // A command that already printed its one document (the proxy does, when it starts).
        Ok(Value::Null) => ExitCode::from(DOOR_EXIT.load(std::sync::atomic::Ordering::Relaxed)),
        Ok(value) => {
            println!("{value}");
            ExitCode::SUCCESS
        }
        Err(msg) => {
            eprintln!("ds-rs: {msg}");
            ExitCode::FAILURE
        }
    }
}
