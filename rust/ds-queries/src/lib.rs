//! The read-only `ds` query commands, answered byte for byte as the Python CLI prints them.
//!
//! Each command here only reads `studio.db` and prints one JSON document. The Python it
//! replaces is `interfaces/cli/commands/*.py` over `core/*/queries.py`; the SQL is copied
//! text for text (ordering, NULL placement and ties are SQLite's, so the same statement is
//! the contract), and the document is written by [`pyout`], which is `json.dumps(.., indent=2)`
//! and a text-mode `print`.
//!
//! The rule for everything in this crate is the router's: where Rust cannot reproduce what
//! Python would do, [`run`] returns `None` BEFORE printing anything, and `ds` runs Python. That
//! covers an argument spelling argparse would read differently ([`args`]), a home or
//! database Python would resolve or guard differently, a schema Python's `_connect` would
//! first migrate or refuse ([`gate`]), a value Python would choke on (a BLOB, text that is
//! not UTF-8, a number where a string is sliced), and any SQL error ([`db`]). Nothing is
//! written, ever: the connection is read-only.

pub mod args;
pub mod client;
pub mod db;
pub mod design_brief;
pub mod gate;
pub mod project;
pub mod pyout;
pub mod work_order;

pub use gate::Env;

use args::{Opt, Parsed, Shape};
use pyout::J;

/// What a command produced: its standard output text (text-mode newlines included) and its
/// exit code.
#[derive(Debug, PartialEq, Eq)]
pub struct Outcome {
    pub stdout: String,
    pub code: u8,
}

const VERBOSE: Opt = Opt {
    name: "verbose",
    spellings: &["--verbose", "-v"],
    value: false,
};

const fn command(
    words: &'static [&'static str],
    operands: usize,
    options: &'static [Opt],
) -> Shape {
    Shape {
        words,
        operands,
        options,
    }
}

const WO_LIST: Shape = command(
    &["work-order", "list"],
    0,
    &[
        Opt {
            name: "project",
            spellings: &["--project"],
            value: true,
        },
        Opt {
            name: "status",
            spellings: &["--status"],
            value: true,
        },
    ],
);
const WO_TASKS: Shape = command(&["work-order", "tasks"], 1, &[VERBOSE]);
const TASK_LIST: Shape = command(&["task", "list"], 1, &[VERBOSE]);
const WO_SHOW: Shape = command(&["work-order", "show"], 1, &[]);
const PROJECT_LIST: Shape = command(
    &["project", "list"],
    0,
    &[
        Opt {
            name: "status",
            spellings: &["--status"],
            value: true,
        },
        Opt {
            name: "include_deleted",
            spellings: &["--include-deleted"],
            value: false,
        },
    ],
);
const PROJECT_STATUS: Shape = command(&["project", "status"], 1, &[]);
const PROJECT_NEXT: Shape = command(&["project", "next"], 1, &[]);
const MILESTONE_LIST: Shape = command(&["milestone", "list"], 1, &[]);
const CLIENT_LIST: Shape = command(
    &["client", "list"],
    0,
    &[Opt {
        name: "include_archived",
        spellings: &["--include-archived"],
        value: false,
    }],
);
const CLIENT_SHOW: Shape = command(&["client", "show"], 1, &[]);
const PROFILE_LIST: Shape = command(&["profile", "list"], 0, &[]);
const PROFILE_SHOW: Shape = command(&["profile", "show"], 0, &[]);
const DESIGN_BRIEF_SHOW: Shape = command(&["design-brief", "show"], 1, &[]);

/// Every command this crate answers, as the router names them.
pub const ROUTES: &[&[&str]] = &[
    &["work-order", "list"],
    &["work-order", "tasks"],
    &["work-order", "show"],
    &["task", "list"],
    &["project", "list"],
    &["project", "status"],
    &["project", "next"],
    &["milestone", "list"],
    &["client", "list"],
    &["client", "show"],
    &["profile", "list"],
    &["profile", "show"],
    &["design-brief", "show"],
];

#[derive(Clone, Copy)]
enum Command {
    ListWorkOrders,
    ListTasks,
    ShowWorkOrder,
    ListProjects,
    ProjectStatus,
    NextWorkOrder,
    ListMilestones,
    ListClients,
    ShowClient,
    ListProfiles,
    ShowActiveProfile,
    ShowDesignBrief,
}

impl Command {
    /// True where Python opens the authority through `_connect`, which migrates first; the
    /// client and profile reads use a bare `sqlite3.connect` and do not.
    fn migrates(self) -> bool {
        !matches!(
            self,
            Command::ListClients
                | Command::ShowClient
                | Command::ListProfiles
                | Command::ShowActiveProfile
        )
    }
}

/// `print(json.dumps(result, indent=2)); return 0 if result.get("ok") else 1`.
fn answer((doc, ok): (J, bool)) -> Outcome {
    Outcome {
        stdout: pyout::print_json(&doc),
        code: u8::from(!ok),
    }
}

fn dispatch(command: Command, parsed: &Parsed, env: &Env) -> Option<Outcome> {
    let (_home, db) = gate::locate(parsed.home.as_deref(), env)?;
    let conn = if command.migrates() {
        gate::open(&db, env)?
    } else {
        gate::open_unmigrated(&db)?
    };
    let operand = || parsed.operands[0].as_str();
    let result = match command {
        Command::ListWorkOrders => {
            work_order::list(&conn, parsed.value("project"), parsed.value("status"))?
        }
        Command::ListTasks => work_order::tasks(&conn, operand(), parsed.switch("verbose"))?,
        Command::ShowWorkOrder => work_order::show(&conn, operand())?,
        Command::ListProjects => project::list(
            &conn,
            // `--status` defaults to `active`.
            parsed.value("status").unwrap_or("active"),
            parsed.switch("include_deleted"),
        )?,
        Command::ProjectStatus => project::status(&conn, operand())?,
        Command::NextWorkOrder => project::next(&conn, operand())?,
        Command::ListMilestones => project::milestones(&conn, operand())?,
        Command::ListClients => client::list(&conn, parsed.switch("include_archived"))?,
        Command::ShowClient => client::show(&conn, operand())?,
        Command::ListProfiles => client::profiles(&conn)?,
        Command::ShowActiveProfile => client::active_profile(&conn)?,
        Command::ShowDesignBrief => {
            let (stdout, code) = design_brief::show(&conn, operand())?;
            return Some(Outcome { stdout, code });
        }
    };
    Some(answer(result))
}

/// Answer one `ds` invocation (the arguments after the program name), or `None` when it is
/// not a command this crate answers identically.
pub fn run(args: &[String], env: &Env) -> Option<Outcome> {
    for (shape, command) in [
        (&WO_LIST, Command::ListWorkOrders),
        (&WO_TASKS, Command::ListTasks),
        (&TASK_LIST, Command::ListTasks),
        (&WO_SHOW, Command::ShowWorkOrder),
        (&PROJECT_LIST, Command::ListProjects),
        (&PROJECT_STATUS, Command::ProjectStatus),
        (&PROJECT_NEXT, Command::NextWorkOrder),
        (&MILESTONE_LIST, Command::ListMilestones),
        (&CLIENT_LIST, Command::ListClients),
        (&CLIENT_SHOW, Command::ShowClient),
        (&PROFILE_LIST, Command::ListProfiles),
        (&PROFILE_SHOW, Command::ShowActiveProfile),
        (&DESIGN_BRIEF_SHOW, Command::ShowDesignBrief),
    ] {
        if let Some(parsed) = args::parse(args, shape) {
            return dispatch(command, &parsed, env);
        }
    }
    None
}
