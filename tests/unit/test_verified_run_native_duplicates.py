"""Duplicate detection for JavaScript, TypeScript and Rust (work order 78881aa0, task e87cc211).

The Rust analyser is replaced by a stand-in that fingerprints a file's text with its whitespace and local names removed
(``_fake_run``), so these test what the registry and the check do with ``ds-rs`` output. What the real binary returns is
checked in ``tests/install_checks/test_native_ds_rs.py``.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

import pytest

from core.verified_runs import native
from core.verified_runs.duplicates import MIN_NODES, Registry, check_duplicates, language_family
from core.verified_runs.pyfunctions import (
    ChangeSet,
    Changed,
    NativeChanges,
    Rename,
    extract_functions,
)

TS_BODY = "export function {name}(rows, key) {{ const out = []; for (const r of rows) {{ out.push(r[key]); }} return out; }}\n"
RS_BODY = "pub fn {name}(rows: &[u32]) -> u32 {{ let mut t = 0; for r in rows {{ t += r; }} t }}\n"
PY_BODY = "def {name}(rows, key):\n    out = []\n    for r in rows:\n        out.append(r[key])\n    return out\n"


def _fake_run(*args):
    """Stand-in for ``ds-rs ast functions FILE``: one function per file, its fingerprint blind to name and spacing."""
    assert args[:2] == ("ast", "functions")
    text = Path(args[2]).read_text(encoding="utf-8")
    name = re.search(r"(?:function|fn)\s+(\w+)", text).group(1)
    shape = re.sub(r"\s+", "", text.replace(name, "_"))
    grams = {f"g{i}": 1 for i in range(60)}
    if "NEARCOPY" in text:  # a copy that differs in a handful of structure runs
        grams = {**{f"g{i}": 1 for i in range(55)}, "x1": 1, "x2": 1, "x3": 1}
        shape += "different"
    return [
        {
            "path": args[2],
            "qualname": name,
            "start_line": 1,
            "end_line": 3,
            "params": ["rows"],
            "full_hash": "f" + shape,
            "body_hash": "b" + shape,
            "fingerprint": hashlib.sha256(shape.encode()).hexdigest(),
            "nodes": MIN_NODES + 20,
            "grams": grams,
        }
    ]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setattr(native, "binary", lambda: "ds-rs-fake")
    monkeypatch.setattr(native, "_run", _fake_run)


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    target = tmp_path / "target"
    (target / "web" / "node_modules" / "dep").mkdir(parents=True)
    (target / "src").mkdir()
    (target / "tests").mkdir()
    _git(target, "init", "-q", "-b", "main")
    (target / "web" / "util.ts").write_text(TS_BODY.format(name="pluck"), encoding="utf-8")
    (target / "web" / "node_modules" / "dep" / "index.js").write_text(
        TS_BODY.format(name="vendored"), encoding="utf-8"
    )
    (target / "src" / "sum.rs").write_text(RS_BODY.format(name="total"), encoding="utf-8")
    (target / "src" / "util.py").write_text(PY_BODY.format(name="pluck_py"), encoding="utf-8")
    (target / "tests" / "t.ts").write_text(TS_BODY.format(name="in_tests"), encoding="utf-8")
    _git(target, "add", "-A")
    _git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    return target


@pytest.fixture
def registry(tmp_path: Path, repo: Path) -> Registry:
    reg = Registry(tmp_path / "reg" / "duplicates.db")
    reg.refresh(repo, "HEAD")
    return reg


def _info(rel: str, source_template: str, name: str):
    return native.functions_of_source(rel, source_template.format(name=name))[0]


def _rows(registry: Registry):
    with registry._connect() as conn:
        return {(r["path"], r["qualname"]) for r in conn.execute("SELECT * FROM functions")}


def test_the_registry_indexes_typescript_and_rust_functions_but_not_vendored_or_test_trees(
    registry,
):
    assert _rows(registry) == {
        ("web/util.ts", "pluck"),
        ("src/sum.rs", "total"),
        ("src/util.py", "pluck_py"),
    }


def test_without_the_binary_only_python_is_indexed_as_before(monkeypatch, tmp_path, repo):
    monkeypatch.setattr(native, "binary", lambda: None)
    reg = Registry(tmp_path / "plain.db")
    report = reg.refresh(repo, "HEAD")
    assert _rows(reg) == {("src/util.py", "pluck_py")} and report.files == 1


def test_a_file_the_binary_cannot_read_does_not_stop_the_index(monkeypatch, tmp_path, repo):
    def refuse(*args):
        raise native.NativeError("syntax error at line 1")

    monkeypatch.setattr(native, "_run", refuse)
    reg = Registry(tmp_path / "broken.db")
    reg.refresh(repo, "HEAD")
    assert _rows(reg) == {("src/util.py", "pluck_py")}


def test_a_renamed_typescript_copy_is_an_exact_duplicate_of_the_existing_function(registry):
    copy = _info("web/other.ts", TS_BODY, "extract")
    report = check_duplicates(registry, ChangeSet(native=NativeChanges(added=[copy])), "run1")
    assert report.status == "FLAGGED"
    [flag] = report.flags
    assert [(c.key, c.kind) for c in flag.candidates] == [("web/util.ts::pluck", "exact")]
    assert "exact duplicate of web/util.ts::pluck" in flag.detail


def test_a_changed_rust_function_that_now_copies_another_is_flagged(registry):
    before = _info("src/new.rs", "pub fn {name}() {{ }}\n", "thing")
    after = _info("src/new.rs", RS_BODY, "thing")
    changes = ChangeSet(native=NativeChanges(changed=[Changed(before, after, False)]))
    report = check_duplicates(registry, changes, "run1")
    assert report.status == "FLAGGED"
    assert [c.key for c in report.flags[0].candidates] == ["src/sum.rs::total"]


def test_a_docs_only_native_change_is_not_searched(registry):
    same = _info("web/util.ts", TS_BODY, "pluck")
    changes = ChangeSet(native=NativeChanges(changed=[Changed(same, same, True)]))
    assert check_duplicates(registry, changes, "run1").status == "CLEAR"


def test_a_function_the_run_removed_or_renamed_away_is_not_a_candidate(registry):
    old = _info("web/util.ts", TS_BODY, "pluck")
    copy = _info("web/moved.ts", TS_BODY, "pluck")
    removed = ChangeSet(native=NativeChanges(added=[copy], removed=[old]))
    assert check_duplicates(registry, removed, "run1").status == "CLEAR"
    renamed = ChangeSet(
        native=NativeChanges(added=[copy], renamed=[Rename(old, _info("web/z.ts", TS_BODY, "z"))])
    )
    assert check_duplicates(registry, renamed, "run1").status == "CLEAR"


def test_functions_are_compared_only_within_their_language_family(registry):
    # ``as_rust`` has the TypeScript function's exact fingerprint; it must not be offered the TypeScript function.
    as_rust = _info("src/copy.rs", TS_BODY, "extract")
    assert as_rust.fingerprint == _info("web/util.ts", TS_BODY, "pluck").fingerprint
    assert "web/util.ts::pluck" not in [c.key for c in registry.candidates(as_rust)]
    # ...and the TypeScript copy is offered it, so the filter is what hid it.
    as_ts = _info("web/copy.ts", TS_BODY, "extract")
    assert "web/util.ts::pluck" in [c.key for c in registry.candidates(as_ts)]
    as_py = extract_functions(PY_BODY.format(name="extract"), "src/copy.py")["extract"]
    assert [c.key for c in registry.candidates(as_py, min_nodes=1, threshold=0.0)] == [
        "src/util.py::pluck_py"
    ]


def test_language_family_groups_javascript_with_typescript():
    assert {language_family(p) for p in ("a.js", "a.jsx", "a.mjs", "a.ts", "a.tsx", "a.cts")} == {
        "js"
    }
    assert language_family("a.rs") == "rust" and language_family("a.py") == "python"
    assert language_family("a.md") == ""


def test_a_near_copy_is_a_near_candidate_when_the_binary_prints_grams(registry):
    near = _info("web/near.ts", TS_BODY.replace("const out", "const out /*NEARCOPY*/"), "nearby")
    [cand] = registry.candidates(near)
    assert (cand.key, cand.kind) == ("web/util.ts::pluck", "near") and cand.strength >= 0.8


def test_a_binary_that_prints_no_grams_still_finds_exact_copies_and_no_near_ones(
    monkeypatch, registry
):
    def old_binary(*args):
        return [{k: v for k, v in f.items() if k != "grams"} for f in _fake_run(*args)]

    monkeypatch.setattr(native, "_run", old_binary)
    copy = _info("web/c.ts", TS_BODY, "again")
    assert [(c.key, c.kind) for c in registry.candidates(copy)] == [("web/util.ts::pluck", "exact")]
    near = _info("web/near.ts", TS_BODY.replace("const out", "const out /*NEARCOPY*/"), "nearby")
    assert registry.candidates(near) == []


def test_functions_of_source_is_none_for_a_file_too_large_or_unreadable(monkeypatch):
    assert native.functions_of_source("a.ts", "x" * (native.MAX_SOURCE_BYTES + 1)) is None

    def refuse(*args):
        raise native.NativeError("nope")

    monkeypatch.setattr(native, "_run", refuse)
    assert native.functions_of_source("a.ts", "function f( {") is None
