//! The authority doors of `ds client | profile | project | milestone | design-brief | task`
//! behind `ds-rs ds ...` (the crate `ds-doors`, module `cli`).
//!
//! Unlike `spool ingest`, these lines carry flags of their own, so they cannot go through the
//! `--home`-only parser of `compat.rs`. This module takes the line whole and answers it only
//! when ALL of these hold; otherwise it declines (exit 78 before anything is written) and Python
//! answers:
//!
//! * the line starts with `--home DIR` (or `--home=DIR`) and then a command from
//!   [`ds_doors::cli::routes`]: `ds` reads `--home` before the command, and an environment
//!   home is the installed app's own business (only Python can read the home recorded in its
//!   venv);
//! * `DIR` is an existing directory whose `state/studio.db` is an authority with a schema
//!   (Python's creation guard decides the rest), at the schema version the doors were ported
//!   against;
//! * the rest of the line is exactly spelled (`ds_doors::cli` declines abbreviations,
//!   `--flag=value` oddities, values that look like flags and anything it does not carry).

use std::path::PathBuf;

use crate::compat::{self, Env, Outcome};

/// `(group, command)` pairs, as the words `ds-rs ds --routes` lists.
pub fn routes() -> impl Iterator<Item = Vec<&'static str>> {
    ds_doors::cli::routes().map(|(g, c)| vec![g, c])
}

/// The leading `--home`, and the rest of the line.
fn split_home(args: &[String]) -> Option<(&str, &[String])> {
    match args {
        [flag, value, rest @ ..] if flag == "--home" => Some((value, rest)),
        [first, rest @ ..] => first.strip_prefix("--home=").map(|v| (v, rest)),
        [] => None,
    }
}

fn is_door_command(args: &[String]) -> bool {
    match args {
        [g, c, ..] => ds_doors::cli::routes().any(|(group, command)| g == group && c == command),
        _ => false,
    }
}

/// `None`: not one of these commands (the caller carries on). `Some(None)`: one of them, and
/// Python must answer. `Some(Some(out))`: answered.
pub fn run(args: &[String], env: &Env) -> Option<Option<Outcome>> {
    // A line with `--home` anywhere but first is still one of these commands, and a decline.
    let mine =
        split_home(args).map_or_else(|| is_door_command(args), |(_, rest)| is_door_command(rest));
    if !mine {
        return None;
    }
    Some(answer(args, env))
}

fn answer(args: &[String], env: &Env) -> Option<Outcome> {
    let (home, rest) = split_home(args)?;
    if home.is_empty() || home.starts_with('~') {
        return None;
    }
    let base = PathBuf::from(&env.cwd);
    let given = std::path::Path::new(home);
    let joined = if given.is_absolute() {
        given.to_path_buf()
    } else {
        base.join(given)
    };
    if !joined.is_dir() {
        return None;
    }
    // `Path(args.home).resolve()`.
    let home = ds_doors::roots::resolve_path(&joined);
    let db = home.join("state").join("studio.db");
    if !compat::has_authority_schema(&db) {
        return None;
    }
    let mut door_env = ds_doors::Env::live(db, home.join("events"));
    door_env.cwd = Some(env.cwd.clone());
    match ds_doors::cli::answer(&door_env, rest) {
        ds_doors::cli::Outcome::Declined(_) => None,
        ds_doors::cli::Outcome::Answered(a) => Some(Outcome {
            stdout: compat::text_mode(&a.stdout),
            stderr: compat::text_mode(&a.stderr),
            code: u8::try_from(a.code).unwrap_or(1),
        }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| s.to_string()).collect()
    }

    fn env(cwd: &std::path::Path) -> Env<'static> {
        static NONE: fn(&str) -> Option<String> = |_| None;
        Env {
            var: &NONE,
            cwd: cwd.to_path_buf(),
        }
    }

    #[test]
    fn only_the_listed_commands_are_claimed() {
        let dir = tempfile::tempdir().unwrap();
        let e = env(dir.path());
        assert!(run(&args(&["spool", "ingest"]), &e).is_none());
        assert!(run(&args(&["--home", "h", "spool", "ingest"]), &e).is_none());
        assert!(run(&args(&["client"]), &e).is_none());
        assert!(run(&args(&["client", "cost"]), &e).is_none());
        // Read verbs routed by ds-queries are not claimed here: no verb is on two routes.
        assert!(run(&args(&["--home", "h", "client", "list"]), &e).is_none());
        assert!(run(&args(&["--home", "h", "project", "status", "p"]), &e).is_none());
        assert!(run(&args(&["--home", "h", "client", "cost"]), &e).is_none());
        assert!(run(&args(&["project", "start", "x"]), &e).is_none());
    }

    #[test]
    fn a_line_without_a_leading_home_is_declined() {
        let dir = tempfile::tempdir().unwrap();
        let e = env(dir.path());
        // Claimed (it is a door command) and declined: Python answers, with its own error.
        assert_eq!(run(&args(&["client", "archive"]), &e), Some(None));
        assert_eq!(
            run(&args(&["client", "archive", "--home", "h"]), &e),
            Some(None)
        );
        assert_eq!(
            run(&args(&["--debug", "--home", "h", "client", "archive"]), &e),
            None,
            "a global flag before the command is not a leading --home line"
        );
    }

    #[test]
    fn a_home_that_is_not_a_directory_with_an_authority_is_declined() {
        let dir = tempfile::tempdir().unwrap();
        let e = env(dir.path());
        for home in ["", "~/x", "missing"] {
            assert_eq!(
                run(&args(&["--home", home, "client", "archive"]), &e),
                Some(None),
                "{home:?}"
            );
        }
        // An existing directory with no authority in it.
        let line = args(&["--home", dir.path().to_str().unwrap(), "client", "archive"]);
        assert_eq!(run(&line, &e), Some(None));
    }
}
