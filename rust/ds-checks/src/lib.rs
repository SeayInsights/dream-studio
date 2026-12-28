//! Executing close gates: the part of a work order's close that runs commands and queries.
//!
//! `ds-authority` ports the close-gate preview, which never executes anything. This crate ports
//! what Python's `core/work_orders/verify_executor.py` does when it does:
//!
//! * `executor`: SQL-CHECK (a read-only connection to the authority) and TEST-CHECK (a command
//!   in the work order's project root, under a wall-clock limit that kills the whole process
//!   tree) and `run_executable_checks` over a work order's tasks;
//! * `gates`: `executable_ac` and `all_tests_pass` over those results, with Python's wording;
//! * `shlex`: `shlex.split`, which `cmd:` targets are parsed with;
//! * `main_ci`: the red-`main` read a close refuses on (`gh run list`, behind a trait).
//!
//! Not ported: project-root resolution (`project_roots.py`: git, checkout binding, container
//! discovery; the caller names the root), the telemetry event per check, the originating-symptom
//! re-run, the gates that read `.planning`, the LLM grader, and the close itself.

pub mod executor;
pub mod gates;
pub mod main_ci;
pub mod shlex;

pub use executor::{
    cmd_argv, results_json, run_executable_checks, run_sql_check, run_test_check, Check, CmdForm,
    Options, Results,
};
pub use gates::{
    all_tests_pass, all_tests_pass_observed, executable_ac, executable_ac_observed, AcOutcome,
};
pub use main_ci::{
    main_ci_blocks_close, main_ci_status, main_ci_warning, project_repo_root, RealRunner,
    Subprocess,
};
