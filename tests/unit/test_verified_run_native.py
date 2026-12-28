"""The Rust analyser as the harness calls it: the process is replaced, so these test what this side does with it.

What the real binary returns is checked in ``tests/install_checks/test_native_ds_rs.py`` (and in CI's Rust job).
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from core.verified_runs import native, pyfunctions
from core.verified_runs.pyfunctions import ChangeSet, analyze_capture
from core.verified_runs.verdict import gate_analysis


def _fn(name: str, start: int = 1, end: int = 2, **extra):
    return {
        "path": "x",
        "qualname": name,
        "start_line": start,
        "end_line": end,
        "params": ["a"],
        "full_hash": f"full-{name}",
        "body_hash": f"body-{name}",
        "fingerprint": f"fp-{name}",
        "nodes": 7,
        **extra,
    }


def _diff(added=(), removed=(), changed=(), renamed=()):
    return {
        "added": list(added),
        "removed": list(removed),
        "changed": list(changed),
        "renamed": list(renamed),
    }


@pytest.fixture
def fake_binary(monkeypatch):
    monkeypatch.setattr(native, "binary", lambda: "ds-rs-fake")


def _completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(["x"], returncode, stdout, stderr)


# ---- running the binary -----------------------------------------------------------------------------------------


def test_binary_is_the_named_file_else_the_one_on_path(monkeypatch, tmp_path):
    exe = tmp_path / "ds-rs-here"
    exe.write_text("x")
    monkeypatch.setenv("DS_RS_BIN", str(exe))
    assert native.binary() == str(exe) and native.available()
    monkeypatch.setenv("DS_RS_BIN", str(tmp_path / "missing"))
    assert native.binary() is None  # a named binary that is not there is not replaced by another
    monkeypatch.delenv("DS_RS_BIN")
    monkeypatch.setattr(native.shutil, "which", lambda name: "/usr/bin/ds-rs")
    assert native.binary() == "/usr/bin/ds-rs"
    monkeypatch.setattr(native.shutil, "which", lambda name: None)
    assert native.binary() is None and not native.available()


def test_only_languages_the_binary_reads_are_handled():
    for rel in ("a.ts", "a.tsx", "a.js", "a.jsx", "a.mjs", "a.cjs", "a.mts", "a.cts", "src/lib.rs"):
        assert native.handles(rel), rel
    for rel in ("a.py", "a.md", "a.go", "Makefile", "a.rs.bak"):
        assert not native.handles(rel), rel


def test_the_binary_runs_without_stdin_under_a_timeout_and_with_only_the_environment_it_needs(
    fake_binary, monkeypatch
):
    seen = {}

    def fake_run(argv, **kw):
        seen.update(argv=argv, **kw)
        return _completed('{"ok": true}')

    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("PATH", "/bin")
    monkeypatch.setattr(native.subprocess, "run", fake_run)
    assert native._run("ast", "functions", "f.ts") == {"ok": True}
    assert seen["argv"] == ["ds-rs-fake", "ast", "functions", "f.ts"]
    assert seen["timeout"] == native.TIMEOUT_S and seen["stdin"] == subprocess.DEVNULL
    assert "ANTHROPIC_API_KEY" not in seen["env"] and seen["env"]["PATH"] == "/bin"


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (_completed("", 1, "ds-rs: f.ts: syntax error at line 3\n"), "syntax error at line 3"),
        (_completed("", 2, ""), "exited 2"),
        (_completed("not json"), "not JSON"),
    ],
)
def test_a_failed_or_garbled_run_is_a_native_error(fake_binary, monkeypatch, result, message):
    monkeypatch.setattr(native.subprocess, "run", lambda *a, **k: result)
    with pytest.raises(native.NativeError, match=message):
        native._run("ast", "functions", "f.ts")


@pytest.mark.parametrize("exc", [subprocess.TimeoutExpired("x", 1), FileNotFoundError("gone")])
def test_a_timeout_or_a_missing_executable_is_a_native_error(fake_binary, monkeypatch, exc):
    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(native.subprocess, "run", boom)
    with pytest.raises(native.NativeError, match="could not be run"):
        native._run("ast", "functions", "f.ts")


def test_no_binary_is_a_native_error(monkeypatch):
    monkeypatch.setattr(native, "binary", lambda: None)
    with pytest.raises(native.NativeError, match="not found"):
        native._run("ast", "functions", "f.ts")


# ---- one file ---------------------------------------------------------------------------------------------------


def test_a_diff_becomes_function_infos_named_for_the_file_not_the_temporary_copy(
    fake_binary, monkeypatch
):
    calls = []

    def fake_run(*args):
        calls.append(args)
        return _diff(
            added=[_fn("new")],
            removed=[_fn("gone")],
            changed=[
                {"before": _fn("edit", 1, 2), "after": _fn("edit", 1, 3), "docs_only": False},
                {"before": _fn("doc"), "after": _fn("doc"), "docs_only": True},
            ],
            renamed=[{"before": _fn("old"), "after": _fn("fresh")}],
        )

    monkeypatch.setattr(native, "_run", fake_run)
    added, changed, removed, renamed, problem = native.diff_source("web/app.ts", "old", "new")
    assert problem is None
    assert [f.key for f in added] == [("web/app.ts", "new")]
    assert [f.key for f in removed] == [("web/app.ts", "gone")]
    assert [(c.after.end_lineno, c.docs_only) for c in changed] == [(3, False), (2, True)]
    assert [(r.before.qualname, r.after.qualname) for r in renamed] == [("old", "fresh")]
    info = added[0]
    assert (info.lineno, info.end_lineno, info.params, info.nodes) == (1, 2, ("a",), 7)
    assert (info.full_hash, info.body_hash, info.fingerprint) == ("full-new", "body-new", "fp-new")
    # Both versions were written to temporary files that keep the extension, and the files are gone.
    (args,) = calls
    assert (
        args[:2] == ("ast", "diff")
        and args[2].endswith("before.ts")
        and args[3].endswith("after.ts")
    )


def test_a_file_that_did_not_exist_or_was_deleted_is_compared_against_an_empty_one(
    fake_binary, monkeypatch
):
    texts = []

    def fake_run(*args):
        from pathlib import Path

        texts.append((Path(args[2]).read_text(), Path(args[3]).read_text()))
        return _diff()

    monkeypatch.setattr(native, "_run", fake_run)
    native.diff_source("a.rs", None, "fn f() {}")
    native.diff_source("a.rs", "fn f() {}", None)
    assert texts == [("", "fn f() {}"), ("fn f() {}", "")]


def test_a_before_that_does_not_parse_is_treated_as_empty_but_an_after_that_does_not_is_reported(
    fake_binary, monkeypatch
):
    def fake_run(*args):
        from pathlib import Path

        before, after = Path(args[2]).read_text(), Path(args[3]).read_text()
        if "BROKEN" in before:
            raise native.NativeError("before: syntax error at line 1")
        if "BROKEN" in after:
            raise native.NativeError("after: syntax error at line 9")
        return _diff(added=[_fn("f")])

    monkeypatch.setattr(native, "_run", fake_run)
    added, *_rest, problem = native.diff_source("a.ts", "BROKEN(", "function f() {}")
    assert problem is None and [f.qualname for f in added] == ["f"]
    *_rest, problem = native.diff_source("a.ts", "function f() {}", "BROKEN(")
    assert problem == "after: syntax error at line 9"
    *_rest, problem = native.diff_source("a.ts", "BROKEN(", "BROKEN(")
    assert problem == "after: syntax error at line 9"
    *_rest, problem = native.diff_source("a.ts", None, "BROKEN(")
    assert problem == "after: syntax error at line 9"


def test_a_missing_before_is_not_retried_when_the_after_fails(fake_binary, monkeypatch):
    calls = []

    def fake_run(*args):
        calls.append(args)
        raise native.NativeError("syntax error at line 1")

    monkeypatch.setattr(native, "_run", fake_run)
    for before in (None, "", "  \n"):
        calls.clear()
        *_rest, problem = native.diff_source("a.ts", before, "function (")
        assert problem == "syntax error at line 1" and len(calls) == 1, repr(before)


def test_a_file_over_the_size_cap_is_not_read(fake_binary, monkeypatch):
    monkeypatch.setattr(native, "_run", lambda *a: pytest.fail("a huge file reached the binary"))
    big = "x" * (native.MAX_SOURCE_BYTES + 1)
    *_rest, problem = native.diff_source("a.ts", None, big)
    assert "larger than" in problem
    *_rest, problem = native.diff_source("a.ts", big, "ok")
    assert "larger than" in problem


# ---- the change set ---------------------------------------------------------------------------------------------


def _capture(monkeypatch, files, texts):
    """A capture of ``files`` whose before/after text is ``texts[(commit, rel)]``."""
    monkeypatch.setattr(
        pyfunctions, "_show", lambda workspace, commit, rel: texts.get((commit, rel))
    )
    return (
        SimpleNamespace(base_commit="base"),
        SimpleNamespace(commit="head", changed_files=list(files)),
    )


def test_a_typescript_change_is_analysed_when_the_binary_is_there(fake_binary, monkeypatch):
    monkeypatch.setattr(
        native,
        "diff_source",
        lambda rel, before, after: ([native._info(rel, _fn("render"))], [], [], [], None),
    )
    ws, cap = _capture(monkeypatch, ["web/ui.ts"], {("head", "web/ui.ts"): "function render() {}"})
    changes = analyze_capture(ws, cap)
    assert changes.unsupported == [] and changes.unparsable == [] and changes.verified
    assert [f.key for f in changes.native.added] == [("web/ui.ts", "render")]
    assert changes.added == []  # a contract and a duplicate search are for Python functions
    assert changes.names() == {"web/ui.ts::render"}
    assert gate_analysis(changes).state == "pass"


def test_every_kind_of_native_change_reaches_the_change_set(fake_binary, monkeypatch):
    one, two = native._info("a.rs", _fn("one")), native._info("a.rs", _fn("two"))
    monkeypatch.setattr(
        native,
        "diff_source",
        lambda rel, b, a: (
            [one],
            [pyfunctions.Changed(one, two, False)],
            [two],
            [pyfunctions.Rename(one, two)],
            None,
        ),
    )
    ws, cap = _capture(monkeypatch, ["a.rs"], {("head", "a.rs"): "fn one() {}"})
    native_changes = analyze_capture(ws, cap).native
    assert [len(native_changes.added), len(native_changes.changed)] == [1, 1]
    assert [len(native_changes.removed), len(native_changes.renamed)] == [1, 1]


def test_without_the_binary_the_same_change_is_not_analysed(monkeypatch):
    monkeypatch.setattr(native, "binary", lambda: None)
    ws, cap = _capture(monkeypatch, ["web/ui.ts"], {("head", "web/ui.ts"): "function f() {}"})
    changes = analyze_capture(ws, cap)
    assert changes.unsupported == ["web/ui.ts"] and not changes.verified
    assert changes.native.added == []
    assert gate_analysis(changes).state == "unverified"


def test_a_file_that_does_not_parse_after_the_change_is_unverified_with_the_binary(
    fake_binary, monkeypatch
):
    monkeypatch.setattr(
        native, "diff_source", lambda rel, before, after: ([], [], [], [], "syntax error at line 2")
    )
    ws, cap = _capture(monkeypatch, ["src/lib.rs"], {("head", "src/lib.rs"): "fn ("})
    changes = analyze_capture(ws, cap)
    assert changes.unparsable == ["src/lib.rs"] and changes.unsupported == []
    assert gate_analysis(changes).state == "unverified"


def test_a_language_the_binary_does_not_read_stays_unsupported_even_with_it(
    fake_binary, monkeypatch
):
    monkeypatch.setattr(native, "diff_source", lambda *a: pytest.fail("a .go file was sent"))
    ws, cap = _capture(monkeypatch, ["main.go", "README.md"], {})
    changes = analyze_capture(ws, cap)
    assert changes.unsupported == ["main.go", "README.md"]


def test_the_native_functions_count_for_the_claim_review(fake_binary, monkeypatch):
    monkeypatch.setattr(
        native,
        "diff_source",
        lambda rel, b, a: ([], [], [native._info(rel, _fn("old"))], [], None),
    )
    ws, cap = _capture(monkeypatch, ["a.ts"], {("base", "a.ts"): "function old() {}"})
    changes = analyze_capture(ws, cap)
    assert changes.names(("removed",)) == {"a.ts::old"}
    review = pyfunctions.review_claims([{"function": "a.ts::old", "kind": "changed"}], changes)
    assert review.claimed_not_in_diff == () and review.changed_not_claimed == ()


def test_an_empty_change_set_has_no_native_changes():
    assert ChangeSet().native.added == [] and ChangeSet().names() == set()
