//! The helper's own tests. They live here, an integration test of `ds-golden`, and not in
//! `hermetic.rs`: `ds-native` includes that file by `#[path]` into every one of its test
//! binaries, and a `#[cfg(test)]` module there ran all of these again in each of them.

use ds_golden::hermetic::{clean_command, clean_names, input, is_polluted, INPUTS};
use std::ffi::{OsStr, OsString};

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
    let mut cmd = clean_command("x");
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
