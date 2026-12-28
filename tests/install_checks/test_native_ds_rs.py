"""``ds-rs`` as built: the function analysis the harness calls for JavaScript, TypeScript and Rust.

Machine-specific: it needs the binary (``DS_RS_BIN``, or ``ds-rs`` on PATH). Marked install_check, so it is never collected
by default and FAILS (never skips) when the binary is absent. The Rust CI job runs it against the release build.

    py -m pytest -m install_check tests/install_checks/test_native_ds_rs.py
"""

from __future__ import annotations

import pytest

from core.verified_runs import native

pytestmark = pytest.mark.install_check


def test_the_binary_is_found():
    assert native.available(), "ds-rs is not built: set DS_RS_BIN or put it on PATH"


def test_a_typescript_edit_an_addition_a_removal_and_a_rename():
    before = (
        "export function keep(a: number) { return a + 1; }\n"
        "export function gone() { return 0; }\n"
        "export function oldName(x: number) { return x * 2; }\n"
    )
    after = (
        "export function keep(a: number) { return a + 2; }\n"
        "export function newName(y: number) { return y * 2; }\n"
        "export function fresh() { return 7; }\n"
    )
    added, changed, removed, renamed, problem = native.diff_source("web/m.ts", before, after)
    assert problem is None
    assert [f.qualname for f in added] == ["fresh"]
    assert [f.qualname for f in removed] == ["gone"]
    assert [(c.after.qualname, c.docs_only) for c in changed] == [("keep", False)]
    assert [(r.before.qualname, r.after.qualname) for r in renamed] == [("oldName", "newName")]
    assert added[0].path == "web/m.ts" and added[0].params == ()


def test_rust_and_javascript_are_read_too():
    added, *_rest, problem = native.diff_source(
        "src/lib.rs", None, "pub fn a() {}\nimpl S { pub fn b(&self) {} }\n"
    )
    assert problem is None and sorted(f.qualname for f in added) == ["S.b", "a"]
    added, *_rest, problem = native.diff_source(
        "a.js", "", "const f = (x) => x;\nfunction g() {}\n"
    )
    assert problem is None and sorted(f.qualname for f in added) == ["f", "g"]


def test_a_file_that_does_not_parse_is_reported_with_the_line():
    *_rest, problem = native.diff_source("a.ts", "function f() {}", "function f( {")
    assert problem is not None and "syntax error at line 1" in problem
    # A before that does not parse is not the run's fault.
    added, *_rest, problem = native.diff_source("a.ts", "function f( {", "function g() {}")
    assert problem is None and [f.qualname for f in added] == ["g"]
