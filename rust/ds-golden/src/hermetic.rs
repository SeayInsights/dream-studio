//! A test that does not trust the shell it runs in.
//!
//! `cargo test` hands a test the developer's environment, and so does every child the test
//! starts. A `GIT_DIR` that a git hook exports points every `git` a test runs at the wrong
//! repository; `DS_ACTIVE_TASK_PATH`, `CLAUDE_CODE` or `DREAM_STUDIO_HOME` change what the code
//! under test decides; `DS_PYTHON` changes which interpreter a default is read from. The same
//! test then passes in one shell and fails in the next.
//!
//! Every Rust test therefore goes through this module:
//!
//! * [`command`] is the only way a test starts a process. The child gets no `DS_*`, `GIT_*`,
//!   `DREAM_STUDIO_*` or `CLAUDE*` variable it did not get from the test itself (`.env(..)` after
//!   the call is a deliberate setting and stays).
//! * [`input`] is the only way a test reads one of those variables. A variable is readable only
//!   if it is named in [`INPUTS`], each with the reason it is a legitimate input of the test
//!   run; anything else panics, so a new dependency on the shell has to be written down here.
//! * [`scrub_process`] removes the same variables from the test process, so code under test
//!   that calls `std::env::var` (the executor's `DS_PYTHON`, the doors' `CLAUDE_CODE`) answers
//!   as it would on a machine with an empty environment. It records the [`INPUTS`] first, so
//!   [`input`] still answers, and it runs once per process whichever helper is called first.
//!
//! `tests/unit/test_rust_tests_clean_env.py` fails the build when a test source reads one of
//! these variables, or starts a process, without going through here.

use std::ffi::{OsStr, OsString};
use std::process::Command;
use std::sync::OnceLock;

/// Variable-name prefixes a test must not inherit. Names are compared upper-cased because
/// Windows treats them case-insensitively.
pub const POLLUTED_PREFIXES: &[&str] = &[
    // The studio's own switches: `DS_PYTHON`, `DS_GOLDEN`, `DS_SPOOL_ROOT`, `DS_ROUTER_*` ...
    "DS_",
    // What a git hook exports: `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE` ... A test that
    // builds a scratch repository must never reach the developer's.
    "GIT_",
    // Where an installed authority lives: a test must never read or write the machine's own.
    "DREAM_STUDIO_",
    // `CLAUDE_CODE`, `CLAUDE_SESSION_ID`, `CLAUDECODE`: whether a session is driving the run.
    "CLAUDE",
];

/// The variables a test run may legitimately be given from outside, and why. [`input`] answers
/// these and panics on any other name.
pub const INPUTS: &[(&str, &str)] = &[
    (
        "DS_PYTHON",
        "names the Python >= 3.11 interpreter that can import the repository, for the tests \
         that still run the live reference; without it they search the PATH",
    ),
    (
        "DS_GOLDEN",
        "selects replay (unset), `record` or `check` for the golden fixtures",
    ),
    (
        "DS_CLI_BIN",
        "points the CLI tests at another binary, which CI sets to the stripped release build",
    ),
    (
        "DS_PERF_STRICT",
        "opts the context-packet timing test into its tight target on a machine that is quiet",
    ),
    (
        "DS_DUMP_SCENARIOS",
        "a directory to write each door scenario into, for regenerating the reference by hand",
    ),
];

/// Does `name` belong to the families a test must not inherit?
pub fn is_polluted(name: &OsStr) -> bool {
    let upper = name.to_string_lossy().to_uppercase();
    POLLUTED_PREFIXES.iter().any(|p| upper.starts_with(p))
}

/// The members of `names` a test must not inherit.
pub fn polluted<I>(names: I) -> Vec<OsString>
where
    I: IntoIterator<Item = OsString>,
{
    names.into_iter().filter(|n| is_polluted(n)).collect()
}

/// Take every polluted name in `names` out of `cmd`'s environment. [`clean`] is this over the
/// process's own variables; the names are a parameter so a test can say which ones.
pub fn clean_names<I>(cmd: &mut Command, names: I) -> &mut Command
where
    I: IntoIterator<Item = OsString>,
{
    for name in polluted(names) {
        cmd.env_remove(name);
    }
    cmd
}

/// The polluted variables this process holds right now.
pub fn polluted_here() -> Vec<OsString> {
    polluted(std::env::vars_os().map(|(k, _)| k))
}

/// Take every polluted variable the process holds out of `cmd`'s environment. A variable set on
/// `cmd` afterwards with `.env(..)` is the test's own and stays.
pub fn clean(cmd: &mut Command) -> &mut Command {
    clean_names(cmd, polluted_here())
}

/// A command that starts clean: [`clean`] over `Command::new(program)`, in a process that is
/// itself [scrubbed](scrub_process). The one way a test starts a process.
pub fn command(program: impl AsRef<OsStr>) -> Command {
    scrub_process();
    clean_command(program)
}

/// [`command`] without touching this process's own environment. For a test binary that is its
/// own child and reads the variables its parent set for it.
pub fn clean_command(program: impl AsRef<OsStr>) -> Command {
    let mut cmd = Command::new(program);
    clean(&mut cmd);
    cmd
}

static RECORDED: OnceLock<Vec<(&'static str, Option<String>)>> = OnceLock::new();

/// Record the [`INPUTS`] this process was started with, then remove every polluted variable
/// from it. Idempotent; the first call in the process does the work and the rest wait for it.
pub fn scrub_process() {
    RECORDED.get_or_init(|| {
        let recorded = INPUTS
            .iter()
            .map(|(name, _)| (*name, std::env::var(name).ok()))
            .collect();
        for name in polluted_here() {
            std::env::remove_var(name);
        }
        recorded
    });
}

/// The value an [`INPUTS`] variable had when the process started; `None` if it was unset.
/// Panics for a name that is not an input, so the list above stays the whole list.
pub fn input(name: &str) -> Option<String> {
    scrub_process();
    RECORDED
        .get()
        .expect("scrub_process recorded the inputs")
        .iter()
        .find(|(known, _)| known.eq_ignore_ascii_case(name))
        .unwrap_or_else(|| {
            panic!(
                "{name} is not a sanctioned test input; add it to ds_golden::hermetic::INPUTS \
                 with the reason a test run may be given it"
            )
        })
        .1
        .clone()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn os(names: &[&str]) -> Vec<OsString> {
        names.iter().map(OsString::from).collect()
    }

    #[test]
    fn the_four_families_are_polluted_and_nothing_else() {
        for name in [
            "DS_PYTHON",
            "DS_ROUTER_PYTHON",
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "DREAM_STUDIO_HOME",
            "CLAUDE_CODE",
            "CLAUDECODE",
            "git_dir",
            "Ds_Golden",
        ] {
            assert!(is_polluted(OsStr::new(name)), "{name}");
        }
        for name in [
            "PATH",
            "HOME",
            "SystemRoot",
            "TEMP",
            "RUSTFLAGS",
            "CARGO_MANIFEST_DIR",
            "DSN",
            "GITHUB_TOKEN",
            "XDG_DS_HOME",
        ] {
            assert!(!is_polluted(OsStr::new(name)), "{name}");
        }
    }

    #[test]
    fn a_variable_the_test_sets_after_the_clean_stays() {
        let mut cmd = Command::new("x");
        clean_names(&mut cmd, os(&["GIT_DIR", "PATH", "DS_X"]));
        cmd.env("GIT_DIR", "mine");
        let envs: Vec<_> = cmd.get_envs().collect();
        let value = |n: &str| envs.iter().find(|(k, _)| *k == OsStr::new(n)).unwrap().1;
        assert_eq!(value("GIT_DIR"), Some(OsStr::new("mine")));
        assert_eq!(value("DS_X"), None, "removed, not set");
        assert!(envs.iter().all(|(k, _)| *k != OsStr::new("PATH")));
    }

    #[test]
    #[should_panic(expected = "not a sanctioned test input")]
    fn an_unlisted_variable_is_not_an_input() {
        input("DS_SOMETHING_ELSE");
    }

    #[test]
    fn every_input_is_a_polluted_name_with_a_reason() {
        for (name, why) in INPUTS {
            assert!(
                is_polluted(OsStr::new(name)),
                "{name} would pass through anyway"
            );
            assert!(why.len() > 20, "{name} needs a reason");
        }
    }
}
