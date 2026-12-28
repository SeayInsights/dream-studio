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
pub mod db;
pub mod gate;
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

const WO_LIST: Shape = Shape {
    words: &["work-order", "list"],
    operands: 0,
    options: &[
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
};
const WO_TASKS: Shape = Shape {
    words: &["work-order", "tasks"],
    operands: 1,
    options: &[VERBOSE],
};
const TASK_LIST: Shape = Shape {
    words: &["task", "list"],
    operands: 1,
    options: &[VERBOSE],
};
const WO_SHOW: Shape = Shape {
    words: &["work-order", "show"],
    operands: 1,
    options: &[],
};

/// Every command this crate answers, as the router names them.
pub const ROUTES: &[&[&str]] = &[
    &["work-order", "list"],
    &["work-order", "tasks"],
    &["work-order", "show"],
    &["task", "list"],
];

#[derive(Clone, Copy)]
enum Command {
    ListWorkOrders,
    ListTasks,
    ShowWorkOrder,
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
    let conn = gate::open(&db, env)?;
    let result = match command {
        Command::ListWorkOrders => {
            work_order::list(&conn, parsed.value("project"), parsed.value("status"))?
        }
        Command::ListTasks => {
            work_order::tasks(&conn, &parsed.operands[0], parsed.switch("verbose"))?
        }
        Command::ShowWorkOrder => work_order::show(&conn, &parsed.operands[0])?,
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
    ] {
        if let Some(parsed) = args::parse(args, shape) {
            return dispatch(command, &parsed, env);
        }
    }
    None
}
