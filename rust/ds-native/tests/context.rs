//! The context packet: the function's source, what it calls and what calls it, each bounded.

use std::fs;
use std::path::Path;

use ds_native::context::{context_packet, ContextError, Limits, Site};

fn write(root: &Path, rel: &str, text: &str) {
    let p = root.join(rel);
    fs::create_dir_all(p.parent().unwrap()).unwrap();
    fs::write(p, text).unwrap();
}

fn repo() -> tempfile::TempDir {
    let d = tempfile::tempdir().unwrap();
    let r = d.path();
    write(
        r,
        "app/core.py",
        "def target(a):\n    helper(a)\n    shared()\n    os.path.join(a)\n    return a\n\ndef helper(x):\n    return x\n\ndef shared():\n    pass\n\ndef recursive():\n    recursive()\n",
    );
    write(
        r,
        "app/other.py",
        "def shared():\n    pass\n\ndef caller_one():\n    target(1)\n\nclass K:\n    def caller_two(self):\n        self.target(2)\n    def target(self):\n        pass\n",
    );
    write(r, "web/ui.ts", "export function render() { target(3); }\n");
    write(
        r,
        "build/skip.py",
        "def target(): pass\ndef c(): target()\n",
    );
    write(r, ".gitignore", "build/\n");
    d
}

fn site(path: &str, qualname: &str, start: usize, end: usize) -> Site {
    Site {
        path: path.into(),
        qualname: qualname.into(),
        start_line: start,
        end_line: end,
    }
}

#[test]
fn a_packet_has_the_source_the_definitions_it_calls_and_its_callers() {
    let d = repo();
    let p = context_packet(d.path(), "app/core.py", "target", Limits::default(), None).unwrap();
    assert_eq!(p.target, site("app/core.py", "target", 1, 5));
    assert_eq!(
        p.source,
        "def target(a):\n    helper(a)\n    shared()\n    os.path.join(a)\n    return a"
    );
    assert_eq!(p.source_lines_omitted, 0);

    let names: Vec<&str> = p.callees.iter().map(|c| c.name.as_str()).collect();
    // Defined names first (helper, shared), then the ones the repository does not define.
    assert_eq!(names, ["helper", "shared", "join"]);
    assert_eq!(
        p.callees[0].definitions,
        [site("app/core.py", "helper", 7, 8)]
    );
    // Two definitions of `shared`: the caller's own file first.
    assert_eq!(
        p.callees[1].definitions,
        [
            site("app/core.py", "shared", 10, 11),
            site("app/other.py", "shared", 1, 2)
        ]
    );
    assert!(p.callees[2].definitions.is_empty());

    // Callers: the same file's, then by path. `K.target` is another function of that name and is
    // not a caller of this one; `self.target(2)` calls a `target`, so `K.caller_two` is listed.
    assert_eq!(
        p.callers,
        [
            site("app/other.py", "caller_one", 4, 5),
            site("app/other.py", "K.caller_two", 8, 9),
            site("web/ui.ts", "render", 1, 1),
        ]
    );
    assert_eq!((p.callers_omitted, p.callees_omitted), (0, 0));
}

#[test]
fn a_function_is_not_its_own_caller() {
    let d = repo();
    let p = context_packet(
        d.path(),
        "app/core.py",
        "recursive",
        Limits::default(),
        None,
    )
    .unwrap();
    assert!(p.callers.is_empty());
    assert_eq!(p.callees[0].name, "recursive");
}

#[test]
fn a_method_is_found_by_its_qualified_name_and_called_by_its_plain_one() {
    let d = repo();
    let p = context_packet(
        d.path(),
        "app/other.py",
        "K.target",
        Limits::default(),
        None,
    )
    .unwrap();
    assert_eq!(p.target, site("app/other.py", "K.target", 10, 11));
    assert!(p.callers.iter().any(|c| c.qualname == "caller_one"));
}

#[test]
fn every_part_is_bounded_and_says_how_much_it_left_out() {
    let d = repo();
    let limits = Limits {
        max_source_lines: 2,
        max_callers: 1,
        max_callees: 2,
        max_definitions: 1,
    };
    let p = context_packet(d.path(), "app/core.py", "target", limits, None).unwrap();
    assert_eq!(p.source, "def target(a):\n    helper(a)");
    assert_eq!(p.source_lines_omitted, 3);
    assert_eq!(p.callees.len(), 2);
    assert_eq!(p.callees_omitted, 1);
    assert_eq!(p.callees[1].definitions.len(), 1);
    assert_eq!(p.callees[1].more_definitions, 1);
    assert_eq!(p.callers, [site("app/other.py", "caller_one", 4, 5)]);
    assert_eq!(p.callers_omitted, 2);
}

#[test]
fn a_file_that_is_missing_unparsable_or_lacks_the_function_is_an_error_not_an_empty_packet() {
    let d = repo();
    write(d.path(), "bad.py", "def f(:\n");
    let err = |path: &str, q: &str| {
        context_packet(d.path(), path, q, Limits::default(), None)
            .unwrap_err()
            .to_string()
    };
    assert_eq!(
        err("nope.py", "f"),
        "nope.py: not a source file under the root"
    );
    assert!(err("bad.py", "f").starts_with("bad.py: syntax error at line 1"));
    assert_eq!(
        err("app/core.py", "missing"),
        "app/core.py defines no function missing"
    );
    assert!(matches!(
        context_packet(d.path(), "build/skip.py", "target", Limits::default(), None),
        Err(ContextError::Unreadable { .. })
    ));
}

#[test]
fn a_cache_does_not_change_the_packet() {
    let d = repo();
    let cache = d.path().join("cache.json");
    let cold = context_packet(
        d.path(),
        "app/core.py",
        "target",
        Limits::default(),
        Some(&cache),
    )
    .unwrap();
    let warm = context_packet(
        d.path(),
        "app/core.py",
        "target",
        Limits::default(),
        Some(&cache),
    )
    .unwrap();
    let none = context_packet(d.path(), "app/core.py", "target", Limits::default(), None).unwrap();
    assert_eq!(cold, warm);
    assert_eq!(cold, none);
}

#[test]
fn the_caller_in_the_targets_own_file_and_its_own_definition_come_first() {
    let d = repo();
    write(
        d.path(),
        "zzz.py",
        "def shared():\n    pass\n\ndef target():\n    shared()\n\ndef zcaller():\n    target()\n",
    );
    write(d.path(), "aaa.py", "def acaller():\n    target()\n");
    let p = context_packet(d.path(), "zzz.py", "target", Limits::default(), None).unwrap();
    assert_eq!(p.callees[0].definitions[0], site("zzz.py", "shared", 1, 2));
    assert_eq!(p.callers[0], site("zzz.py", "zcaller", 7, 8));
    assert_eq!(p.callers[1].path, "aaa.py");
}

#[test]
fn a_name_defined_twice_in_one_scope_is_called_by_its_plain_name() {
    let d = tempfile::tempdir().unwrap();
    write(
        d.path(),
        "m.py",
        "def twice():\n    pass\n\ndef twice():\n    pass\n\ndef user():\n    twice()\n",
    );
    let p = context_packet(d.path(), "m.py", "user", Limits::default(), None).unwrap();
    let defs: Vec<&str> = p.callees[0]
        .definitions
        .iter()
        .map(|s| s.qualname.as_str())
        .collect();
    assert_eq!(defs, ["twice", "twice#2"]);
    let q = context_packet(d.path(), "m.py", "twice#2", Limits::default(), None).unwrap();
    assert_eq!(q.callers, [site("m.py", "user", 7, 8)]);
}

#[test]
fn the_source_is_cut_at_the_lines_python_would_cut_it() {
    let d = tempfile::tempdir().unwrap();
    fs::write(
        d.path().join("crlf.py"),
        "def a():\r\n    return 1\r\n\r\ndef b():\r\n    return 2\r\n",
    )
    .unwrap();
    fs::write(
        d.path().join("cr.py"),
        "def a():\r    return 1\rdef b():\r    return 2\r",
    )
    .unwrap();
    for file in ["crlf.py", "cr.py"] {
        let p = context_packet(d.path(), file, "b", Limits::default(), None).unwrap();
        assert_eq!(p.source, "def b():\n    return 2", "{file}");
    }
}
