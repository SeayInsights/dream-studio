//! `scan_dir` on a crate written to disk, on the file system of the machine that runs the test.
//!
//! `src/layout.rs` judges names alone, so what these cases say must not depend on the OS: a file
//! created as `src/MAIN.RS` is listed as `MAIN.RS` on Linux, macOS and Windows alike. Two names that
//! differ only in case are one file on a case-insensitive file system, so that case is written only
//! when the file system keeps both.

use std::collections::{BTreeSet, HashMap};
use std::fs;
use std::path::{Path, PathBuf};

use ds_kernel_scan::scan_dir;

fn crate_dir(name: &str, files: &[(&str, &str)]) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("ds-kernel-scan-{}-{name}", std::process::id()));
    let _ = fs::remove_dir_all(&dir);
    for (rel, text) in files {
        let path = dir.join(rel);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, text).unwrap();
    }
    dir
}

fn layout_of(dir: &Path, extra: &[&str]) -> BTreeSet<String> {
    let extra: Vec<String> = extra.iter().map(|s| s.to_string()).collect();
    let scan = scan_dir(dir, &extra, &[], HashMap::new()).unwrap();
    let _ = fs::remove_dir_all(dir);
    scan.layout
}

#[test]
fn a_crate_with_ordinary_names_has_no_layout_problem() {
    let dir = crate_dir(
        "plain",
        &[
            ("Cargo.toml", ""),
            ("src/lib.rs", ""),
            ("src/a/mod.rs", ""),
            ("src/bin/x.rs", ""),
            ("src/bin/y/main.rs", ""),
        ],
    );
    assert_eq!(layout_of(&dir, &[]), BTreeSet::new());
}

#[test]
fn a_root_spelled_with_upper_case_is_refused_on_every_file_system() {
    for name in [
        "src/MAIN.RS",
        "src/LIB.RS",
        "src/lib.RS",
        "src/main.RS",
        "src/bin/x/MAIN.RS",
        "src/a/MOD.RS",
    ] {
        // Never beside a `src/lib.rs` it could be the same file as, on a case-insensitive system.
        let dir = crate_dir("upper", &[("src/other.rs", ""), (name, "fn main() {}\n")]);
        let got = layout_of(&dir, &[]);
        assert!(got.iter().any(|p| p.starts_with(name)), "{name}: {got:?}");
    }
}

#[test]
fn a_directory_of_another_spelling_is_refused() {
    // Each is the only spelling in its crate, so a case-insensitive file system lists it as written
    // and `src.is_dir()` is true there for `SRC` as well.
    for (files, flagged) in [
        (vec![("SRC/lib.rs", "")], "SRC"),
        (vec![("src/lib.rs", ""), ("CARGO.TOML", "")], "CARGO.TOML"),
        (vec![("src/lib.rs", ""), ("src/BIN/x.rs", "")], "src/BIN"),
    ] {
        let dir = crate_dir("dirs", &files);
        let got = layout_of(&dir, &[]);
        assert!(
            got.iter().any(|p| p.starts_with(flagged)),
            "{flagged}: {got:?}"
        );
    }
}

#[test]
fn two_files_that_differ_only_in_case_are_refused_where_the_file_system_keeps_both() {
    let dir = crate_dir("pair", &[("src/lib.rs", ""), ("src/a.rs", "")]);
    fs::write(dir.join("src/A.rs"), "").unwrap();
    let both = fs::read_dir(dir.join("src")).unwrap().count() == 3;
    let got = layout_of(&dir, &[]);
    if both {
        assert!(
            got.iter().any(|p| p.contains("differ only in case")),
            "{got:?}"
        );
    } else {
        assert!(got.is_empty(), "one file, spelled once: {got:?}");
    }
}

#[test]
fn a_build_script_listed_beside_a_variant_of_its_name_is_refused() {
    // `tools/GEN.RS` first, then the name the manifest gives: two files where the file system is
    // case-sensitive, and one, still listed as `GEN.RS`, where it is not.
    let dir = crate_dir(
        "script",
        &[("src/lib.rs", ""), ("tools/GEN.RS", "fn main() {}\n")],
    );
    fs::write(dir.join("tools/gen.rs"), "fn main() {}\n").unwrap();
    let got = layout_of(&dir, &["tools/gen.rs"]);
    assert!(
        got.iter()
            .any(|p| p.starts_with("tools/GEN.RS") && p.contains("build script")),
        "{got:?}"
    );
}

#[test]
fn a_link_under_src_is_refused_not_followed() {
    let dir = crate_dir("link", &[("src/lib.rs", ""), ("elsewhere/x.rs", "")]);
    let target = dir.join("elsewhere");
    let link = dir.join("src/linked");
    #[cfg(unix)]
    let made = std::os::unix::fs::symlink(&target, &link).is_ok();
    #[cfg(windows)]
    let made = std::os::windows::fs::symlink_dir(&target, &link).is_ok();
    if !made {
        // A Windows account without the privilege to make links: the rule is covered by the unit
        // tests of `layout.rs`, which name a link without making one.
        let _ = fs::remove_dir_all(&dir);
        return;
    }
    let got = layout_of(&dir, &[]);
    assert!(
        got.iter()
            .any(|p| p.starts_with("src/linked") && p.contains("symbolic link")),
        "{got:?}"
    );
}

/// Make `link` a symbolic link to the directory `target`. `false` when it could not be made (a
/// Windows account without the privilege): the junction form of the same rule is made, and its
/// refusal checked through the program the gate runs, by `tests/unit/test_kernel_dependency_policy.py`.
fn make_dir_link(target: &Path, link: &Path) -> bool {
    #[cfg(unix)]
    let made = std::os::unix::fs::symlink(target, link).is_ok();
    #[cfg(windows)]
    let made = std::os::windows::fs::symlink_dir(target, link).is_ok();
    made
}

#[test]
fn a_crate_directory_that_is_itself_a_link_is_refused() {
    // A workspace member `rust/ds-b` that is a link to `rust/ds-b-real`: cargo builds the target,
    // and a checkout without links has a text file there.
    let real = crate_dir("rootlink-real", &[("src/lib.rs", ""), ("Cargo.toml", "")]);
    let link = real.with_file_name(format!("ds-kernel-scan-{}-rootlink", std::process::id()));
    let _ = fs::remove_dir_all(&link);
    if !make_dir_link(&real, &link) {
        let _ = fs::remove_dir_all(&real);
        return;
    }
    let scan = scan_dir(&link, &[], &[], HashMap::new()).unwrap();
    let _ = fs::remove_dir_all(&link); // removes a junction, or the files of a symlink's target
    let _ = fs::remove_dir_all(&real);
    assert!(
        scan.layout
            .iter()
            .any(|p| p.starts_with(".:") && p.contains("the crate directory itself")),
        "{:?}",
        scan.layout
    );
    // The same directory reached by its own name is clean.
    let again = crate_dir("rootlink-plain", &[("src/lib.rs", ""), ("Cargo.toml", "")]);
    assert_eq!(layout_of(&again, &[]), BTreeSet::new());
}

#[test]
fn a_directory_nested_too_deep_is_refused_and_not_silently_dropped() {
    let mut rel = String::from("src");
    for n in 0..40 {
        rel.push_str(&format!("/d{n}"));
    }
    let dir = crate_dir("deep", &[("src/lib.rs", ""), (&format!("{rel}/x.rs"), "")]);
    let got = layout_of(&dir, &[]);
    assert!(
        got.iter().any(|p| p.contains("nested more than")),
        "{got:?}"
    );
}

#[test]
fn a_name_with_a_character_that_is_not_ascii_is_taken_for_the_name_cargo_opens() {
    // Creatable on every file system, unlike a trailing dot (Windows drops it): the long s, a
    // letter with an accent and an `l` with a stroke each stand for the ASCII letter beside them.
    for (name, flagged) in [
        ("\u{17f}rc/lib.rs", "\u{17f}rc"),
        ("Cargo.tom\u{142}", "Cargo.tom\u{142}"),
        ("t\u{e9}sts/x.rs", "t\u{e9}sts"),
    ] {
        let dir = crate_dir("unicode", &[("src/lib.rs", ""), (name, "")]);
        let got = layout_of(&dir, &[]);
        assert!(
            got.iter()
                .any(|p| p.starts_with(flagged) && p.contains("is spelled other than")),
            "{flagged}: {got:?}"
        );
    }
    // A name beside them that is not near one cargo opens is left alone.
    let dir = crate_dir("far", &[("src/lib.rs", ""), ("r\u{e9}sum\u{e9}.md", "")]);
    assert_eq!(layout_of(&dir, &[]), BTreeSet::new());
}

#[test]
fn the_directories_above_a_build_script_are_listed_for_a_variant_of_their_names() {
    // `tools/gen/make.rs` is the script; `t\u{f3}ols` could be `tools` and `tools/g\u{e9}n` could be
    // `gen`, both on a file system that folds names and neither on one that does not.
    let dir = crate_dir(
        "above",
        &[
            ("src/lib.rs", ""),
            ("tools/gen/make.rs", "fn main() {}\n"),
            ("tools/g\u{e9}n/x.rs", ""),
            ("t\u{f3}ols/x.rs", ""),
        ],
    );
    let got = layout_of(&dir, &["tools/gen/make.rs"]);
    for flagged in ["t\u{f3}ols", "tools/g\u{e9}n"] {
        assert!(
            got.iter().any(|p| p.starts_with(flagged)
                && p.contains("a directory of the build script `tools/gen/make.rs`")),
            "{flagged}: {got:?}"
        );
    }
}
