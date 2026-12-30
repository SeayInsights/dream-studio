//! The `ds work-order` commands that change the authority and print a document with no id or
//! timestamp in it, answered by `ds-rs ds ...` as the Python CLI answers them.
//!
//! The doors are `ds-doors` (`status`, `ordering`); this module is the part `compat.rs` owns
//! for every routed command: the exact argument contract ([`crate::wo_args`], over the shared
//! parser in `ds-queries`), where the authority and the spool are and whether Python's own open
//! of the authority would be a plain open of the same schema (both `ds_queries::gate`, shared
//! with the read commands), and how the document is printed. Anywhere Rust cannot answer what
//! Python would, [`run`] returns `None` BEFORE it has read or written anything, and `ds` runs
//! Python.
//!
//! Python's write commands open the authority with `_connect`, which sets WAL, and runs
//! `run_migrations`: a pending migration is applied (a released one) or skipped with a warning
//! on standard error (an unreleased one), and a database newer than the code raises. A routed
//! write therefore proceeds only on an authority already at the newest shipped migration
//! (`gate::Stderr::Exact`): otherwise Rust would write into a schema Python had just changed,
//! or stay silent where Python warns.
//!
//! The home is resolved as `ds` does: `--home` beats everything, else `DREAM_STUDIO_HOME`.
//! With neither (an installed app defaults to the home recorded in its own venv, which only
//! Python can read), with a home spelled with `~`, or with `DREAM_STUDIO_DB_PATH` naming a
//! different file than `<home>/state/studio.db`, the answer is Python's. The spool is
//! `<home>/events`, or `DS_SPOOL_ROOT` when no `--home` was given and it is set.

use ds_authority::artifacts;
use ds_doors::{amend, carry, delete, impact, ordering, status};
use ds_queries::args::Shape as Core;
use ds_queries::gate::{self, Stderr};
use serde_json::Value;

use crate::compat::{queries_env, Env, Outcome};
use crate::wo_args::{int, parse, Opt, Parsed, Shape};

const NEWLINE: &str = if cfg!(windows) { "\r\n" } else { "\n" };

const NOTE: Opt = Opt {
    name: "note",
    spellings: &["--note"],
    value: true,
};

/// A command with `operands` text operands and `options`, nothing else argparse checks.
const fn plain(words: &'static [&'static str], operands: usize, options: &'static [Opt]) -> Shape {
    Shape {
        core: Core {
            words,
            operands,
            options,
        },
        required: &[],
        choices: &[],
        int_operands: &[],
    }
}

const BLOCK: Shape = Shape {
    core: Core {
        words: &["work-order", "block"],
        operands: 1,
        options: &[Opt {
            name: "reason",
            spellings: &["--reason"],
            value: true,
        }],
    },
    required: &["reason"],
    choices: &[],
    int_operands: &[],
};
const UNBLOCK: Shape = plain(&["work-order", "unblock"], 1, &[]);
const REVIEW: Shape = plain(&["work-order", "review"], 1, &[NOTE]);
const PUSHED: Shape = plain(&["work-order", "pushed"], 1, &[NOTE]);
const CI_FAILED: Shape = plain(&["work-order", "ci-failed"], 1, &[NOTE]);
const SET_ORDER: Shape = Shape {
    core: Core {
        words: &["work-order", "set-order"],
        operands: 2,
        options: &[],
    },
    required: &[],
    choices: &[],
    int_operands: &[1],
};
const DELETE: Shape = Shape {
    core: Core {
        words: &["work-order", "delete"],
        operands: 1,
        options: &[Opt {
            name: "reason",
            spellings: &["--reason"],
            value: true,
        }],
    },
    required: &["reason"],
    choices: &[],
    int_operands: &[],
};
/// The four impact classes are switches, in the order the artifact lists them.
const AFFIRM_IMPACT: Shape = plain(
    &["work-order", "affirm-impact"],
    1,
    &[
        Opt {
            name: "auth",
            spellings: &["--auth"],
            value: false,
        },
        Opt {
            name: "contract",
            spellings: &["--contract"],
            value: false,
        },
        Opt {
            name: "migration",
            spellings: &["--migration"],
            value: false,
        },
        Opt {
            name: "changelog",
            spellings: &["--changelog"],
            value: false,
        },
        NOTE,
    ],
);
const ARTIFACT: Shape = plain(
    &["work-order", "artifact"],
    2,
    &[Opt {
        name: "instance",
        spellings: &["--instance"],
        value: true,
    }],
);
const AMEND_BOUNDARY: Shape = Shape {
    core: Core {
        words: &["work-order", "amend-boundary"],
        operands: 1,
        options: &[
            Opt {
                name: "module_boundary",
                spellings: &["--module-boundary"],
                value: true,
            },
            Opt {
                name: "reason",
                spellings: &["--reason"],
                value: true,
            },
        ],
    },
    required: &["module_boundary", "reason"],
    choices: &[],
    int_operands: &[],
};
/// `--task` repeats (`action="append"`): the `[]` in the name says so to the parser.
const CARRY_OVER: Shape = Shape {
    core: Core {
        words: &["work-order", "carry-over"],
        operands: 1,
        options: &[
            Opt {
                name: "task[]",
                spellings: &["--task"],
                value: true,
            },
            Opt {
                name: "title",
                spellings: &["--title"],
                value: true,
            },
            Opt {
                name: "reason",
                spellings: &["--reason"],
                value: true,
            },
        ],
    },
    required: &["task[]", "title", "reason"],
    choices: &[],
    int_operands: &[],
};
const ADD_DEP: Shape = plain(&["work-order", "add-dep"], 2, &[]);
const REMOVE_DEP: Shape = plain(&["work-order", "remove-dep"], 2, &[]);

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
    &["work-order", "delete"],
    &["work-order", "affirm-impact"],
    &["work-order", "artifact"],
    &["work-order", "amend-boundary"],
    &["work-order", "carry-over"],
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
    Delete,
    AffirmImpact,
    Artifact,
    AmendBoundary,
    CarryOver,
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
        (&DELETE, Command::Delete),
        (&AFFIRM_IMPACT, Command::AffirmImpact),
        (&ARTIFACT, Command::Artifact),
        (&AMEND_BOUNDARY, Command::AmendBoundary),
        (&CARRY_OVER, Command::CarryOver),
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
        stderr: String::new(),
        code: u8::from(!ds_doors::is_ok(doc)),
    }
}

/// `print(content)`: the text, a newline, and the platform's newline translation.
fn printed(content: &str) -> Outcome {
    Outcome {
        stdout: format!("{content}\n").replace('\n', NEWLINE),
        stderr: String::new(),
        code: 0,
    }
}

/// `ds work-order artifact ID KIND [--instance KEY]`: a stored artifact's text. Python opens the
/// file with a plain `connect_existing` (no migration), so only the schema check applies. The two
/// answers that go to standard error (an unknown kind, no such artifact) are Python's: this
/// answers only where the artifact is there.
fn artifact(parsed: &Parsed, env: &Env) -> Option<Outcome> {
    let qenv = queries_env(env);
    let (_home, db) = gate::locate(parsed.home.as_deref(), &qenv)?;
    let (id, kind) = (&parsed.operands[0], &parsed.operands[1]);
    if !artifacts::VALID_KINDS.contains(&kind.as_str()) {
        return None;
    }
    let conn = gate::open_unmigrated(&db)?;
    let instance = parsed.value("instance").unwrap_or("");
    let content = artifacts::get_wo_artifact(&conn, id, kind, instance).ok()??;
    Some(printed(&content))
}

/// Answer one `ds` invocation, or `None` when it is not one this module answers identically.
pub fn run(args: &[String], env: &Env) -> Option<Outcome> {
    let (command, parsed) = command_of(args)?;
    if matches!(command, Command::Artifact) {
        return artifact(&parsed, env);
    }
    let qenv = queries_env(env);
    let (home, db) = gate::locate(parsed.home.as_deref(), &qenv)?;
    match command {
        // `connect_existing`: no migration runs, so no migration level to match.
        Command::AffirmImpact | Command::AmendBoundary => {
            gate::open_unmigrated(&db)?;
        }
        _ => {
            gate::open_with(&db, &qenv, Stderr::Exact)?;
        }
    }
    let spool = gate::spool_root(parsed.home.as_deref(), &home, &qenv);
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
        Command::SetOrder => ordering::set_sequence_order(&door_env, id, int(&parsed, 1)),
        Command::AddDep => ordering::add_dependency(&door_env, id, &parsed.operands[1]),
        Command::RemoveDep => ordering::remove_dependency(&door_env, id, &parsed.operands[1]),
        Command::Delete => {
            delete::delete_work_order(&door_env, id, parsed.value("reason").unwrap_or(""))
        }
        Command::AffirmImpact => {
            let touched: Vec<&str> = ["auth", "contract", "migration", "changelog"]
                .into_iter()
                .filter(|class| parsed.switch(class))
                .collect();
            impact::affirm_impact(&door_env, id, &touched, parsed.value("note").unwrap_or(""))
        }
        Command::AmendBoundary => amend::amend_module_boundary(
            &door_env,
            id,
            parsed.value("module_boundary").unwrap_or(""),
            parsed.value("reason").unwrap_or(""),
        ),
        Command::CarryOver => {
            let doc = carry::carry_over(
                &door_env,
                id,
                parsed.values("task[]"),
                parsed.value("reason").unwrap_or(""),
                parsed.value("title").unwrap_or(""),
            )
            .ok()?;
            let mut outcome = answer(&doc);
            if ds_doors::is_ok(&doc) {
                outcome
                    .stdout
                    .push_str(&carry::closing_note(&doc).replace('\n', NEWLINE));
            }
            return Some(outcome);
        }
        Command::Artifact => unreachable!("answered above"),
    };
    doc.ok().map(|doc| answer(&doc))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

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
            &DELETE,
            &AFFIRM_IMPACT,
            &ARTIFACT,
            &AMEND_BOUNDARY,
            &CARRY_OVER,
        ];
        let words: Vec<&[&str]> = shapes.iter().map(|s| s.core.words).collect();
        assert_eq!(words, ROUTES.to_vec());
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
