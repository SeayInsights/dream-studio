//! The names under a kernel crate, read for what a file system lets cargo find that the scan does not.
//!
//! The scan reads a file when its name ends in exactly `.rs`. Cargo and rustc do not ask the
//! directory for a name: they open `src/lib.rs`, `src/main.rs`, `src/bin/<x>/main.rs`, `<mod>.rs`
//! and `<mod>/mod.rs` by the spelling they were given, and a case-insensitive file system (Windows,
//! macOS by default) answers `src/MAIN.RS` to the request for `src/main.rs`. The file is compiled
//! and the scan, which listed `MAIN.RS` and found it does not end in `.rs`, never read it. A
//! case-sensitive one (Linux) answers nothing, so the same tree passed there and failed here.
//!
//! The answer is not to fold case when reading: that would read one tree two ways. A name that
//! could be a different file on another file system is refused, on every one, and a refusal is
//! made from the names alone, so it is the same on Linux, macOS and Windows:
//!
//! * a name under `src/` that is not made of ASCII letters, digits, `_`, `-` and `.`: macOS may
//!   normalise and case-fold a Unicode name (not verified here), Windows drops a trailing dot or
//!   space and reads `:` as the start of a data stream (verified);
//! * a name that ends in `.` (Windows drops it);
//! * a name whose lower-case form ends in `.rs` but which does not end in exactly `.rs`
//!   (`MAIN.RS`, `lib.RS`), and a spelling of `lib.rs`, `main.rs`, `mod.rs` or `build.rs` that is
//!   not that one (`Lib.rs`);
//! * `src`, `Cargo.toml`, `build.rs`, `.cargo`, `rust-toolchain(.toml)`, `examples`, `tests`,
//!   `benches` of the crate directory and `bin` of `src/` spelled in any way a file system could
//!   take for the name (`SRC/`, `CARGO.TOML`, `Cargo.toml.`, `src `, `build.rs::$DATA`, `ſrc`),
//!   and a build script's own name and the directories above it spelled so;
//! * two names of one directory that differ only in case (they are two files here and one there);
//! * a symbolic link or a junction (a checkout that cannot make links writes a text file instead,
//!   and a link can loop), and a directory nested deeper than the scan walks.
//!
//! A name is taken for another by `could_spell`: from the first `:` on is a data stream and is
//! dropped, a trailing dot or space is dropped, ASCII case is ignored, and a character that is not
//! ASCII stands for any text of up to three characters (or none: macOS ignores some code points and
//! folds or normalises others). This is a decision from the names alone, wider than any one file
//! system's rule, so that the answer is the same on every OS. It is not a claim about what a given
//! file system does: Windows trimming, data streams and the lack of any Unicode folding on NTFS were
//! checked, and what macOS does with a Unicode name was not (no macOS machine was available), which
//! is why the rule refuses and does not try to model it. `could_spell` is also written in
//! `core/gates/kernel_dependencies.py`, and both are held to `tests/could_spell.json`.
//!
//! What is not closed here: an 8.3 alias (`MAIN~1.RS`) is not a name cargo is ever asked for, since
//! it can only be the alias of a file that is listed, and a short name set by hand to another file's
//! (`SetFileShortName`, which needs a privilege) is outside what a checkout can contain.

use std::collections::{BTreeMap, BTreeSet};

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Kind {
    File,
    Dir,
    /// A symbolic link or a junction: not followed.
    Link,
    /// Neither a file, a directory nor a link (a pipe, a socket): never read.
    Other,
    /// A directory nested deeper than the scan walks: not listed.
    Deep,
}

/// One entry of a directory: its path relative to the crate directory, `/`-separated.
#[derive(Clone, Debug)]
pub struct Entry {
    pub path: String,
    pub kind: Kind,
}

/// How deep below `src/` the scan lists directories.
pub const MAX_DEPTH: usize = 32;

/// The names of the crate directory that cargo and rustup open by their exact spelling.
const TOP: [&str; 9] = [
    "src",
    "Cargo.toml",
    "build.rs",
    ".cargo",
    "rust-toolchain",
    "rust-toolchain.toml",
    "examples",
    "tests",
    "benches",
];

/// The file names that mean something to rustc or cargo wherever they stand under `src/`.
const SPECIAL: [&str; 4] = ["lib.rs", "main.rs", "mod.rs", "build.rs"];

const WHY: &str = "cargo and rustc open a file by the name they are given, and a case-insensitive file system (Windows, macOS) can answer with a file of another spelling that the scan, which lists names, never read: the name is refused on every OS, not read both ways";

fn split(path: &str) -> (&str, &str) {
    path.rsplit_once('/').unwrap_or(("", path))
}

fn plain_char(c: char) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '.')
}

/// How many ASCII characters a character that is not ASCII may stand for.
const UNICODE_STANDS_FOR: usize = 3;

/// Could a file system answer a request for `canon` with the entry `name`, which is not spelled as
/// `canon`? See the module documentation for the rule.
pub fn could_spell(name: &str, canon: &str) -> bool {
    if name == canon {
        return false;
    }
    let stream = name.split(':').next().unwrap_or(name);
    let key = stream.trim_end_matches(['.', ' ']);
    let want: Vec<char> = canon.to_ascii_lowercase().chars().collect();
    // The positions of `want` that the characters read so far can have reached.
    let mut at: BTreeSet<usize> = BTreeSet::from([0]);
    for c in key.chars() {
        let mut next = BTreeSet::new();
        for &i in &at {
            if c.is_ascii() {
                if want.get(i) == Some(&c.to_ascii_lowercase()) {
                    next.insert(i + 1);
                }
            } else {
                next.extend(i..=(i + UNICODE_STANDS_FOR).min(want.len()));
            }
        }
        at = next;
    }
    at.contains(&want.len())
}

fn lower_rs_not_exact(name: &str) -> bool {
    name.to_lowercase().ends_with(".rs") && !name.ends_with(".rs")
}

/// The sentence for a crate directory that is itself a symbolic link or a junction (the scan lists
/// what it points at, so it would read a tree another checkout does not have).
pub const ROOT_LINK: &str = ".: is a symbolic link or a junction, and is the crate directory itself: cargo builds what it points at, and a checkout that cannot make links writes a text file in its place";

/// What is wrong with the names of `entries` (every entry listed under the crate directory and
/// under `src/`), as sentences that begin with the path. `scripts` are the build scripts' paths: a
/// sibling of one that spells its name with other case is refused.
pub fn problems(entries: &[Entry], scripts: &[String]) -> BTreeSet<String> {
    let mut out = BTreeSet::new();
    let mut siblings: BTreeMap<(String, String), Vec<&str>> = BTreeMap::new();
    for entry in entries {
        let (parent, name) = split(&entry.path);
        siblings
            .entry((parent.to_string(), name.to_lowercase()))
            .or_default()
            .push(&entry.path);
        let top = parent.is_empty();
        let under_src = entry.path.starts_with("src/");
        let path = &entry.path;
        if top {
            for canon in TOP.iter().filter(|canon| could_spell(name, canon)) {
                out.insert(format!("{path}: is spelled other than `{canon}`; {WHY}"));
            }
            if entry.kind == Kind::Link && TOP.contains(&name) {
                out.insert(format!(
                    "{path}: is a symbolic link; a checkout that cannot make links writes a text file there, so cargo would build another thing on another OS"
                ));
            }
        }
        // A build script's own name, and each directory above it, is opened by its spelling too.
        for script in scripts {
            let parts: Vec<&str> = script.split('/').collect();
            for (depth, part) in parts.iter().enumerate() {
                if parent == parts[..depth].join("/") && could_spell(name, part) {
                    out.insert(if depth + 1 == parts.len() {
                        format!("{path}: is spelled other than the build script `{script}`; {WHY}")
                    } else {
                        format!(
                            "{path}: is spelled other than `{part}`, a directory of the build script `{script}`; {WHY}"
                        )
                    });
                }
            }
        }
        if !under_src {
            continue;
        }
        if let Some(bad) = name.chars().find(|&c| !plain_char(c)) {
            out.insert(format!(
                "{path}: has the character {bad:?} in its name; under src/ a name is ASCII letters, digits, `_`, `-` and `.`, since a file system may fold another character to one of those (macOS normalises and case-folds Unicode, Windows drops a trailing dot or space and reads `:` as a data stream)"
            ));
        }
        if name.ends_with('.') {
            out.insert(format!(
                "{path}: has a name that ends in a dot, which Windows drops, so cargo may open a file of another name"
            ));
        }
        if lower_rs_not_exact(name) {
            out.insert(format!(
                "{path}: has a name that ends in `.rs` only when case is ignored; {WHY}"
            ));
        }
        if let Some(canon) = SPECIAL
            .iter()
            .find(|canon| canon.eq_ignore_ascii_case(name) && **canon != name)
        {
            out.insert(format!("{path}: is spelled other than `{canon}`; {WHY}"));
        }
        if parent == "src" && name.eq_ignore_ascii_case("bin") && name != "bin" {
            out.insert(format!("{path}: is spelled other than `bin`; {WHY}"));
        }
        match entry.kind {
            Kind::Link => {
                out.insert(format!(
                    "{path}: is a symbolic link or a junction, which the scan does not follow: a checkout that cannot make links writes a text file there, and a link can loop"
                ));
            }
            Kind::Other => {
                out.insert(format!(
                    "{path}: is neither a file, a directory nor a link, so the scan cannot read it"
                ));
            }
            Kind::Deep => {
                out.insert(format!(
                    "{path}: is nested more than {MAX_DEPTH} directories below src/, deeper than the scan reads"
                ));
            }
            Kind::File | Kind::Dir => {}
        }
    }
    for ((_, _), paths) in siblings {
        if paths.len() > 1 {
            out.insert(format!(
                "{}: two names of one directory differ only in case ({}); they are two files on a case-sensitive file system and one on another",
                paths[0],
                paths.join(", ")
            ));
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn entry(path: &str, kind: Kind) -> Entry {
        Entry {
            path: path.to_string(),
            kind,
        }
    }

    fn files(paths: &[&str]) -> Vec<Entry> {
        paths.iter().map(|p| entry(p, Kind::File)).collect()
    }

    fn said(entries: &[Entry]) -> Vec<String> {
        problems(entries, &[]).into_iter().collect()
    }

    #[test]
    fn the_names_cargo_looks_for_are_clean_as_spelled() {
        let mut entries = files(&[
            "Cargo.toml",
            "build.rs",
            "src/lib.rs",
            "src/main.rs",
            "src/a_b-c.rs",
            "src/a/mod.rs",
            "src/bin/x.rs",
            "src/bin/y/main.rs",
            "src/data.json",
            "src/.keep",
            "src/Upper.rs",
        ]);
        entries.push(entry("src", Kind::Dir));
        entries.push(entry("src/bin", Kind::Dir));
        entries.push(entry("tests", Kind::Dir));
        assert_eq!(said(&entries), Vec::<String>::new());
    }

    #[test]
    fn an_extension_that_differs_only_in_case_is_refused() {
        for name in [
            "src/MAIN.RS",
            "src/LIB.RS",
            "src/lib.RS",
            "src/main.Rs",
            "src/bin/x/MAIN.RS",
            "src/bin/X.RS",
            "src/a/MOD.RS",
            "src/foo.rS",
        ] {
            let got = said(&files(&[name]));
            assert!(
                got.iter()
                    .any(|p| p.starts_with(name) && p.contains("only when case is ignored")),
                "{name}: {got:?}"
            );
        }
    }

    #[test]
    fn a_name_that_is_a_case_variant_of_a_name_rustc_opens_is_refused() {
        for (name, canon) in [
            ("src/Lib.rs", "lib.rs"),
            ("src/Main.rs", "main.rs"),
            ("src/a/Mod.rs", "mod.rs"),
            ("src/BUILD.rs", "build.rs"),
        ] {
            let got = said(&files(&[name]));
            assert!(
                got.iter()
                    .any(|p| p.starts_with(name) && p.contains(&format!("other than `{canon}`"))),
                "{name}: {got:?}"
            );
        }
    }

    #[test]
    fn a_directory_of_the_crate_or_of_src_spelled_with_other_case_is_refused() {
        for (path, canon) in [
            ("SRC", "src"),
            ("Src", "src"),
            ("CARGO.TOML", "Cargo.toml"),
            ("cargo.toml", "Cargo.toml"),
            ("BUILD.RS", "build.rs"),
            (".CARGO", ".cargo"),
            ("RUST-TOOLCHAIN.TOML", "rust-toolchain.toml"),
            ("Rust-Toolchain", "rust-toolchain"),
            ("TESTS", "tests"),
            ("src/BIN", "bin"),
            ("src/Bin", "bin"),
        ] {
            let kind = if path.contains('.') && !path.starts_with('.') {
                Kind::File
            } else {
                Kind::Dir
            };
            let got = said(&[entry(path, kind)]);
            assert!(
                got.iter()
                    .any(|p| p.starts_with(path) && p.contains(&format!("other than `{canon}`"))),
                "{path}: {got:?}"
            );
        }
    }

    #[test]
    fn a_build_script_is_not_spelled_two_ways_beside_itself() {
        let scripts = vec!["tools/gen.rs".to_string()];
        let entries = files(&["tools/GEN.rs", "tools/gen.rs", "other/GEN.rs"]);
        let got: Vec<String> = problems(&entries, &scripts).into_iter().collect();
        assert!(
            got.iter()
                .any(|p| p.starts_with("tools/GEN.rs") && p.contains("build script")),
            "{got:?}"
        );
        assert!(
            !got.iter().any(|p| p.starts_with("other/GEN.rs")),
            "{got:?}"
        );
    }

    #[test]
    fn two_names_that_differ_only_in_case_are_refused_in_any_directory() {
        for pair in [
            ["src/a.rs", "src/A.rs"],
            ["src/x/b.rs", "src/x/B.rs"],
            ["src/foo", "src/Foo"],
            ["gen.rs", "Gen.rs"],
        ] {
            let got = said(&files(&pair));
            assert!(
                got.iter().any(|p| p.contains("differ only in case")),
                "{pair:?}: {got:?}"
            );
        }
        // The same name in two directories is not a pair.
        let got = said(&files(&["src/a/x.rs", "src/b/X.rs"]));
        assert!(
            !got.iter().any(|p| p.contains("differ only in case")),
            "{got:?}"
        );
    }

    #[test]
    fn a_name_the_file_system_may_fold_or_trim_is_refused() {
        for name in [
            "src/main.r\u{17f}",
            "src/caf\u{e9}.rs",
            "src/cafe\u{301}.rs",
            "src/a b.rs",
            "src/main.rs ",
            "src/main.rs:x",
            "src/main.rs.",
            "src/a\\b.rs",
            "src/a\nb.rs",
        ] {
            let got = said(&files(&[name]));
            assert!(got.iter().any(|p| p.starts_with(name)), "{name:?}: {got:?}");
        }
    }

    #[test]
    fn a_link_something_odd_and_a_directory_too_deep_are_refused() {
        for (kind, text) in [
            (Kind::Link, "symbolic link"),
            (Kind::Other, "neither a file"),
            (Kind::Deep, "nested more than"),
        ] {
            let got = said(&[entry("src/x", kind)]);
            assert!(got.iter().any(|p| p.contains(text)), "{kind:?}: {got:?}");
        }
        let got = said(&[entry("src", Kind::Link)]);
        assert!(got.iter().any(|p| p.contains("symbolic link")), "{got:?}");
        // A link outside src/ that cargo never opens by a reserved name is not the scan's concern.
        let got = said(&[entry("docs", Kind::Link)]);
        assert!(got.is_empty(), "{got:?}");
    }

    /// `tests/could_spell.json` is read here and by `tests/unit/test_kernel_dependency_policy.py`
    /// (the same function, in Python), so the two cannot drift apart.
    #[test]
    fn a_name_is_taken_for_another_exactly_as_the_shared_table_says() {
        let table: Vec<(String, String, bool)> =
            serde_json::from_str(include_str!("../tests/could_spell.json")).unwrap();
        assert!(table.len() > 30, "{}", table.len());
        for (name, canon, expected) in table {
            assert_eq!(
                could_spell(&name, &canon),
                expected,
                "{name:?} for {canon:?}"
            );
        }
        // A name of nothing but characters that are not ASCII could stand for anything, and a long
        // one is decided at once (the positions reached are few), not searched for.
        assert!(could_spell(&"\u{e9}".repeat(10_000), "src"));
    }

    #[test]
    fn a_crate_directory_name_taken_for_a_name_cargo_opens_is_refused() {
        for name in [
            "Cargo.toml.",
            "Cargo.toml ",
            "src ",
            "src.",
            "build.rs.",
            "build.rs::$DATA",
            "\u{17f}rc",
            "\u{c5}\u{17f}rc",
            ".cargo.",
            "rust-toolchain.toml.",
            "Tests",
            "BENCHES",
        ] {
            let got = said(&[entry(name, Kind::Dir)]);
            assert!(
                got.iter()
                    .any(|p| p.starts_with(name) && p.contains("is spelled other than")),
                "{name:?}: {got:?}"
            );
        }
        // Names of the crate directory that are not near one cargo opens are left alone, whatever
        // their characters.
        let mut entries = files(&[
            "Cargo.toml",
            "Cargo.lock",
            "README.md",
            "r\u{e9}sum\u{e9}.md",
        ]);
        entries.extend([
            entry(".cargo", Kind::Dir),
            entry("src", Kind::Dir),
            entry("rust-toolchain.toml", Kind::File),
            entry("docs", Kind::Dir),
        ]);
        assert_eq!(said(&entries), Vec::<String>::new());
    }

    #[test]
    fn the_directories_above_a_build_script_and_its_name_are_not_spelled_two_ways() {
        let scripts = vec!["tools/gen/make.rs".to_string()];
        let entries = files(&[
            "Tools/x.rs",
            "tools/gen/make.rs.",
            "tools/GEN",
            "tools/gen/MAKE.RS",
            "other/gen/MAKE.RS",
            "tools/other.rs",
        ]);
        let got: Vec<String> = problems(&entries, &scripts).into_iter().collect();
        // `Tools` is a directory of the crate: cargo opens `tools/gen/make.rs` through it.
        let tools = [entry("Tools", Kind::Dir)];
        let above: Vec<String> = problems(&tools, &scripts).into_iter().collect();
        assert!(
            above
                .iter()
                .any(|p| p.starts_with("Tools:") && p.contains("a directory of the build script")),
            "{above:?}"
        );
        for path in ["tools/gen/make.rs.", "tools/GEN", "tools/gen/MAKE.RS"] {
            assert!(got.iter().any(|p| p.starts_with(path)), "{path}: {got:?}");
        }
        for path in ["other/gen/MAKE.RS", "tools/other.rs"] {
            assert!(!got.iter().any(|p| p.starts_with(path)), "{path}: {got:?}");
        }
    }

    #[test]
    fn two_names_of_the_crate_directory_that_differ_only_in_case_are_a_pair() {
        for pair in [["Tests", "tests"], ["examples", "EXAMPLES"], ["a", "A"]] {
            let entries: Vec<Entry> = pair.iter().map(|p| entry(p, Kind::Dir)).collect();
            let got = said(&entries);
            assert!(
                got.iter().any(|p| p.contains("differ only in case")),
                "{pair:?}: {got:?}"
            );
        }
    }
}
