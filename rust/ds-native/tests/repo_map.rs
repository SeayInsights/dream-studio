//! The repository map: what it lists, what it leaves out, and when it analyses a file again.

use std::fs;
use std::path::Path;
use std::time::{Duration, SystemTime};

use ds_native::ast::Lang;
use ds_native::repo_map::repo_map;

fn write(root: &Path, rel: &str, text: &str) {
    let p = root.join(rel);
    fs::create_dir_all(p.parent().unwrap()).unwrap();
    fs::write(p, text).unwrap();
}

fn set_mtime(path: &Path, secs: u64) {
    let f = fs::File::options().write(true).open(path).unwrap();
    f.set_modified(SystemTime::UNIX_EPOCH + Duration::from_secs(secs))
        .unwrap();
}

fn tree() -> tempfile::TempDir {
    let d = tempfile::tempdir().unwrap();
    let r = d.path();
    write(r, ".gitignore", "build/\n*.gen.py\n");
    write(
        r,
        "src/a.py",
        "def a(x):\n    return x\n\nclass C:\n    def m(self): pass\n",
    );
    write(
        r,
        "src/b.ts",
        "export function b(p: number) { return p; }\n",
    );
    write(r, "lib.rs", "pub fn c() {}\n");
    write(r, "README.md", "# not code\n");
    write(r, "build/out.py", "def generated(): pass\n");
    write(r, "src/x.gen.py", "def ignored(): pass\n");
    write(r, ".hidden/h.py", "def hidden(): pass\n");
    write(r, "src/bad.py", "def broken(:\n");
    d
}

#[test]
fn it_lists_supported_files_and_leaves_out_ignored_hidden_and_other_ones() {
    let d = tree();
    let m = repo_map(d.path(), None).unwrap();
    let paths: Vec<&str> = m.files.iter().map(|f| f.path.as_str()).collect();
    assert_eq!(paths, ["lib.rs", "src/a.py", "src/b.ts", "src/bad.py"]);
    let a = &m.files[1];
    assert_eq!(a.lang, Lang::Python);
    let fns: Vec<(&str, usize, usize)> = a
        .functions
        .iter()
        .map(|f| (f.qualname.as_str(), f.start_line, f.end_line))
        .collect();
    assert_eq!(fns, [("a", 1, 2), ("C.m", 5, 5)]);
    assert_eq!(a.functions[0].params, ["x"]);
    assert_eq!(m.files[2].functions[0].qualname, "b");
    // A file that does not parse is listed with the reason, not dropped.
    assert!(m.files[3].functions.is_empty());
    assert!(m.files[3]
        .error
        .as_deref()
        .unwrap()
        .contains("syntax error"));
    assert_eq!((m.analysed, m.cached), (4, 0));
}

#[test]
fn an_unchanged_file_comes_from_the_cache_and_a_changed_one_is_analysed_again() {
    let d = tree();
    let cache = d.path().join("cache/map.json");
    let first = repo_map(d.path(), Some(&cache)).unwrap();
    assert_eq!((first.analysed, first.cached), (4, 0));
    // Not code, so not mapped, but the cache must not make the map itself a file of the tree.
    let second = repo_map(d.path(), Some(&cache)).unwrap();
    assert_eq!((second.analysed, second.cached), (0, 4));
    assert_eq!(second.files, first.files);

    // Same length, new content, new time.
    set_mtime(&d.path().join("lib.rs"), 1_000_000);
    let before = fs::read(&cache).unwrap();
    write(d.path(), "lib.rs", "pub fn d() {}\n");
    set_mtime(&d.path().join("lib.rs"), 2_000_000);
    let third = repo_map(d.path(), Some(&cache)).unwrap();
    assert_eq!((third.analysed, third.cached), (1, 3));
    assert_eq!(third.files[0].functions[0].qualname, "d");
    assert_ne!(fs::read(&cache).unwrap(), before, "the cache was rewritten");
}

#[test]
fn a_changed_size_with_the_same_time_is_analysed_again() {
    let d = tree();
    let cache = d.path().join("map.json");
    set_mtime(&d.path().join("lib.rs"), 3_000_000);
    repo_map(d.path(), Some(&cache)).unwrap();
    write(d.path(), "lib.rs", "pub fn c() {}\npub fn extra() {}\n");
    set_mtime(&d.path().join("lib.rs"), 3_000_000);
    let m = repo_map(d.path(), Some(&cache)).unwrap();
    assert_eq!(m.files[0].functions.len(), 2);
    assert_eq!(m.analysed, 1);
}

#[test]
fn a_deleted_file_leaves_the_cache_and_an_untouched_tree_does_not_rewrite_it() {
    let d = tree();
    let cache = d.path().join("map.json");
    repo_map(d.path(), Some(&cache)).unwrap();
    fs::remove_file(d.path().join("src/b.ts")).unwrap();
    let m = repo_map(d.path(), Some(&cache)).unwrap();
    assert_eq!((m.analysed, m.cached), (0, 3));
    let text = fs::read_to_string(&cache).unwrap();
    assert!(!text.contains("b.ts"));

    set_mtime(&cache, 1_000);
    repo_map(d.path(), Some(&cache)).unwrap();
    let modified = fs::metadata(&cache).unwrap().modified().unwrap();
    assert_eq!(
        modified,
        SystemTime::UNIX_EPOCH + Duration::from_secs(1_000)
    );
}

#[test]
fn a_corrupt_or_foreign_cache_is_ignored() {
    let d = tree();
    let cache = d.path().join("map.json");
    for junk in ["not json", "{\"version\": 99, \"files\": {}}", "[]"] {
        fs::write(&cache, junk).unwrap();
        let m = repo_map(d.path(), Some(&cache)).unwrap();
        assert_eq!((m.analysed, m.cached), (4, 0), "{junk}");
    }
}

#[test]
fn windows_line_endings_and_a_byte_order_mark_are_read_like_python_reads_them() {
    let d = tempfile::tempdir().unwrap();
    fs::write(
        d.path().join("crlf.py"),
        "\u{feff}def f():\r\n    return 1\r\n\r\ndef g():\r\n    return 2\r\n",
    )
    .unwrap();
    let m = repo_map(d.path(), None).unwrap();
    let spans: Vec<(usize, usize)> = m.files[0]
        .functions
        .iter()
        .map(|f| (f.start_line, f.end_line))
        .collect();
    assert_eq!(spans, [(1, 2), (4, 5)]);
}

#[test]
fn a_byte_order_mark_and_old_mac_line_endings_do_not_move_or_break_a_function() {
    let d = tempfile::tempdir().unwrap();
    fs::write(
        d.path().join("bom.rs"),
        "\u{feff}pub fn a() {}\npub fn b() {}\n",
    )
    .unwrap();
    fs::write(
        d.path().join("bom.js"),
        "\u{feff}function a() {}\nfunction b() {}\n",
    )
    .unwrap();
    fs::write(
        d.path().join("cr.py"),
        "def f():\r    return 1\rdef g():\r    return 2\r",
    )
    .unwrap();
    let m = repo_map(d.path(), None).unwrap();
    for f in &m.files {
        assert_eq!(f.error, None, "{}", f.path);
    }
    let spans = |i: usize| -> Vec<(usize, usize)> {
        m.files[i]
            .functions
            .iter()
            .map(|f| (f.start_line, f.end_line))
            .collect()
    };
    assert_eq!(m.files[0].path, "bom.js");
    assert_eq!(spans(0), [(1, 1), (2, 2)]);
    assert_eq!(spans(1), [(1, 1), (2, 2)]);
    assert_eq!(spans(2), [(1, 2), (3, 4)]);
}
