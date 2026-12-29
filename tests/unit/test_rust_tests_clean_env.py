"""A Rust test never trusts the shell it runs in.

``cargo test`` hands a test the developer's environment, and so does every process the test
starts: a ``GIT_DIR`` exported by a git hook points a test's scratch ``git`` at the wrong
repository, ``CLAUDE_CODE`` or ``DS_ACTIVE_TASK_PATH`` changes what the code under test decides.
``ds_golden::hermetic`` (``rust/ds-golden/src/hermetic.rs``) is the one way around it:
``hermetic::command`` starts a process without the inherited ``DS_*``/``GIT_*``/``DREAM_STUDIO_*``/
``CLAUDE*`` variables, and ``hermetic::input`` reads the few variables a test run may be given on
purpose (``DS_PYTHON``, ``DS_GOLDEN`` ...), each listed with its reason.

This guard reads every Rust test source and fails when one

* starts a process with ``Command::new`` instead of ``hermetic::command`` / ``clean_command``,
* reads an environment variable with ``env::var`` / ``var_os`` by a name in those families (or by
  a name it cannot see, which could be one), or lists the whole environment, or
* sets or removes such a variable in the test process,

unless the exact (file, call) pair is in ``SANCTIONED`` below with the reason it is deliberate.
An entry nothing matches any more fails too, so the list cannot rot into a blanket pass.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUST = ROOT / "rust"

# The helper itself is the one place that touches the environment and `Command` on purpose.
HELPER = "rust/ds-golden/src/hermetic.rs"

FAMILIES = ("DS_", "GIT_", "DREAM_STUDIO_", "CLAUDE")

# (file, "<call>:<name>") -> why a test may do this directly. `<call>` is var, var_os, set_var or
# remove_var; `<name>` is the variable, `<non-literal>` for a name held in a variable. A raw
# `Command::new` is the key `spawn` and a listing of the whole environment `vars:*`.
SANCTIONED: dict[tuple[str, str], str] = {
    (
        "rust/ds-checks/tests/main_ci_parity.rs",
        "var:DS_MAIN_CI_CHILD",
    ): "the child side of a test binary that is its own child: the parent names the behaviour "
    "through this variable (set on the command, not inherited), and the child reads it.",
    (
        "rust/ds-native/tests/contain.rs",
        "var:DS_NATIVE_CHILD",
    ): "the child side of a test binary that is its own child; the parent sets it on the command.",
    (
        "rust/ds-native/tests/contain.rs",
        "var:DS_NATIVE_MARKER",
    ): "the marker file the parent names for the child, set on the command.",
    (
        "rust/ds-doors/tests/cli_grammar.rs",
        "set_var:DS_ACTIVE_TASK_PATH",
    ): "the test is about this variable: the door must decline when it is set. The scrub runs "
    "first (`pin_environment`), so only this deliberate setting is ever in the process.",
    (
        "rust/ds-doors/tests/cli_grammar.rs",
        "remove_var:DS_ACTIVE_TASK_PATH",
    ): "undoes the deliberate setting above.",
    (
        "rust/ds-cli/tests/release_flow.rs",
        "var_os:<non-literal>",
    ): "copies a fixed list of OS essentials (SYSTEMROOT, TEMP ...) into an otherwise empty "
    "environment, none of them in the polluted families.",
}

SPAWN = re.compile(r"\bCommand\s*::\s*new\s*\(")
ENV_CALL = re.compile(
    r"\benv\s*::\s*(?P<call>var|var_os|set_var|remove_var)\s*\(\s*(?P<arg>\"(?P<name>[^\"]*)\"|[^\"\s)][^,)]*)?"
)
ENV_ALL = re.compile(r"\benv\s*::\s*vars(?:_os)?\s*\(")


def strip_comments(text: str) -> str:
    """``text`` with ``//`` and ``/* */`` comments blanked, string and char literals kept."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        two = text[i : i + 2]
        c = text[i]
        if two == "//":
            while i < n and text[i] != "\n":
                i += 1
        elif two == "/*":
            depth = 1
            i += 2
            while i < n and depth:
                if text[i : i + 2] == "/*":
                    depth += 1
                    i += 2
                elif text[i : i + 2] == "*/":
                    depth -= 1
                    i += 2
                else:
                    out.append("\n" if text[i] == "\n" else " ")
                    i += 1
        elif c == "r" and re.match(r'r#*"', text[i:]) and (i == 0 or not text[i - 1].isalnum()):
            hashes = re.match(r"r(#*)\"", text[i:]).group(1)
            end = text.find('"' + hashes, i + 2 + len(hashes))
            end = n if end < 0 else end + 1 + len(hashes)
            # A raw string is data (an embedded script), never Rust code to scan.
            out.append(re.sub(r"[^\n]", " ", text[i:end]))
            i = end
        elif c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i : j + 1])
            i = j + 1
        elif c == "'" and re.match(r"'(\\.[^']*|[^\\'])'", text[i:]):
            m = re.match(r"'(\\.[^']*|[^\\'])'", text[i:])
            out.append(m.group(0))
            i += m.end()
        else:
            out.append(c)
            i += 1
    return "".join(out)


def in_families(name: str) -> bool:
    return name.upper().startswith(FAMILIES)


def findings(text: str) -> set[str]:
    """What in ``text`` reaches the inherited environment: ``spawn`` and ``<call>:<name>`` keys."""
    code = strip_comments(text)
    found: set[str] = set()
    if SPAWN.search(code):
        found.add("spawn")
    if ENV_ALL.search(code):
        found.add("vars:*")
    for m in ENV_CALL.finditer(code):
        name = m.group("name")
        if name is None:
            found.add(f"{m.group('call')}:<non-literal>")
        elif in_families(name):
            found.add(f"{m.group('call')}:{name}")
    return found


def rust_test_sources():
    """The Rust files whose code runs under ``cargo test`` (test dirs, `cfg(test)` tails)."""
    for path in sorted(RUST.glob("*/tests/**/*.rs")):
        yield path, path.read_text(encoding="utf-8")
    for path in sorted(RUST.glob("*/src/**/*.rs")):
        rel = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        if rel.startswith("rust/ds-golden/src/"):
            # ds-golden is test support from top to bottom.
            yield path, text
        elif "#[cfg(test)]" in text:
            yield path, text[text.index("#[cfg(test)]") :]


def scan() -> dict[str, set[str]]:
    seen: dict[str, set[str]] = {}
    for path, text in rust_test_sources():
        rel = path.relative_to(ROOT).as_posix()
        if rel == HELPER:
            continue
        if found := findings(text):
            seen[rel] = found
    return seen


def test_no_rust_test_reads_ds_env_outside_the_helper():
    seen = scan()
    assert (RUST / "ds-golden/src/hermetic.rs").is_file(), "the helper moved: update HELPER"
    violations = []
    for rel, found in sorted(seen.items()):
        for key in sorted(found):
            if (rel, key) not in SANCTIONED:
                violations.append(f"{rel}: {key}")
    assert not violations, (
        "These Rust test sources reach the developer's environment directly. Start processes "
        "with ds_golden::hermetic::command (or clean_command), read an input with "
        "ds_golden::hermetic::input (add it to INPUTS with its reason), or, when the direct use "
        "is deliberate, add the (file, call) pair to SANCTIONED here with the reason:\n  "
        + "\n  ".join(violations)
    )


def test_every_sanctioned_use_still_exists():
    seen = scan()
    stale = [f"{rel}: {key}" for (rel, key) in SANCTIONED if key not in seen.get(rel, set())]
    assert not stale, "SANCTIONED entries nothing matches any more; delete them:\n  " + "\n  ".join(
        stale
    )


def test_every_input_the_helper_lists_has_a_reason_and_is_in_a_polluted_family():
    text = (ROOT / HELPER).read_text(encoding="utf-8")
    block = text[text.index("pub const INPUTS") : text.index("/// Does `name` belong")]
    names = re.findall(r'^\s*"((?:DS_|GIT_|DREAM_STUDIO_|CLAUDE)[A-Z_]*)",', block, re.M)
    assert names, "INPUTS not found"
    assert all(in_families(n) for n in names)


# The scanner itself, on text, so a regression in it cannot hide a real violation.
@pytest.mark.parametrize(
    "line, key",
    [
        ('let v = std::env::var("DS_PYTHON");', "var:DS_PYTHON"),
        ('let v = env::var_os("GIT_DIR");', "var_os:GIT_DIR"),
        ('std::env::var("dream_studio_home").ok()', "var:dream_studio_home"),
        ('let v = std::env::var("CLAUDE_CODE");', "var:CLAUDE_CODE"),
        ('std::env::set_var("DS_ACTIVE_TASK_PATH", "x");', "set_var:DS_ACTIVE_TASK_PATH"),
        ('std::env::remove_var("GIT_INDEX_FILE");', "remove_var:GIT_INDEX_FILE"),
        ("let v = std::env::var_os(name);", "var_os:<non-literal>"),
        ("let all = std::env::vars_os();", "vars:*"),
        ('let c = Command::new("git");', "spawn"),
        ('let c = std::process::Command::new("git");', "spawn"),
    ],
)
def test_the_scanner_flags_a_direct_use(line, key):
    assert key in findings(f"fn t() {{\n    {line}\n}}\n")


@pytest.mark.parametrize(
    "line",
    [
        'let v = std::env::var("PATH");',
        'let v = std::env::var("SystemRoot").unwrap_or_default();',
        'let root = env!("CARGO_MANIFEST_DIR");',
        'let c = hermetic::command("git");',
        "let c = ds_golden::hermetic::clean_command(exe);",
        'let v = ds_golden::hermetic::input("DS_PYTHON");',
        '// std::env::var("DS_PYTHON") is what this used to do',
        '/* Command::new("git") */',
        'let script = r#"Command::new("git")"#;',
    ],
)
def test_the_scanner_does_not_flag_the_helper_comments_or_strings(line):
    assert findings(f"fn t() {{\n    {line}\n}}\n") == set()


def test_a_direct_read_in_a_copy_of_a_real_test_fails_the_guard(tmp_path):
    """The mutation check: add one direct read to a real test and the guard must see it."""
    original = (RUST / "ds-doors/tests/reference_harness.rs").read_text(encoding="utf-8")
    assert findings(original) == set()
    mutated = original.replace(
        "#[test]\nfn repo_root_has_no_extended_length_prefix() {",
        '#[test]\nfn repo_root_has_no_extended_length_prefix() {\n    let _ = std::env::var("DS_PYTHON");',
    ).replace(
        "#[test]\r\nfn repo_root_has_no_extended_length_prefix() {",
        '#[test]\r\nfn repo_root_has_no_extended_length_prefix() {\r\n    let _ = std::env::var("DS_PYTHON");',
    )
    assert mutated != original
    assert findings(mutated) == {"var:DS_PYTHON"}
