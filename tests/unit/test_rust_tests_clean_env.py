"""A Rust test never trusts the shell it runs in.

``cargo test`` hands a test the developer's environment, and so does every process the test
starts: a ``GIT_DIR`` exported by a git hook points a test's scratch ``git`` at the wrong
repository, ``CLAUDE_CODE`` or ``DS_ACTIVE_TASK_PATH`` changes what the code under test decides.
``ds_golden::hermetic`` (``rust/ds-golden/src/hermetic.rs``) is the one way around it:
``hermetic::command`` starts a process without the inherited ``DS_*``/``GIT_*``/``DREAM_STUDIO_*``/
``CLAUDE*`` variables, and ``hermetic::input`` reads the few variables a test run may be given on
purpose (``DS_PYTHON``, ``DS_GOLDEN`` ...), each listed with its reason.

This guard reads every compilation unit a Rust test can live in and fails when one

* starts a process with ``Command::new`` instead of ``hermetic::command`` / ``clean_command``,
* reads an environment variable with ``env::var`` / ``var_os`` by a name in those families (or by
  a name it cannot see, which could be one), or lists the whole environment,
* sets or removes such a variable in the test process, or
* bakes one into the test binary with ``env!`` / ``option_env!``,

in any spelling: ``use std::env::var``, ``use std::env as e``, ``use std::env::*``,
``use std::process::Command as C``, ``type C = std::process::Command``, ``<Command>::new``,
``let f = std::env::var``, ``super::Command::new``, ``crate::C::new``, a metavariable path in a
``macro_rules!`` body, a name written with an escape (``"\\x44S_X"``), ``libc::system``. Names that a
``pub use`` or ``pub type`` anywhere in the tree gives the std items are known in every file, and a
macro whose body reads the environment is a read at each test that invokes it. A crate that starts
processes by itself (``assert_cmd``, ``duct``, ``xshell`` ...) is refused as a dependency. What is
still not read is listed in ``DECLARED_GAPS`` and asserted unflagged. Each (file, call) pair in ``SANCTIONED`` below is deliberate and names
how many times it may occur, so a second read next to a sanctioned one fails. An entry nothing
matches any more, or that matches a different number of times, fails too.

Why a tokenizer and not a Rust parser. The tree-sitter grammar ``ds-native`` carries is Rust-side:
reaching it from this test means building ``ds-native`` (a C toolchain and minutes) on every run of
the Python unit suite, which has no cargo and must give the same answer on every machine, and a
helper binary would need a third-party crate admitted to ``canonical/policies/kernel-dependencies.yaml``
for a check that is not product code. The question asked here is narrow (which paths name
``std::env::*`` or ``std::process::Command``), and Rust answers it with name resolution over ``use``
declarations, ``type`` aliases and paths, all of which a lexer plus a small resolver reads exactly.
What the lexer does not read, it over-approximates (every ``use`` and ``mod`` of a file applies to
all of it, ``crate::``/``self::``/``super::`` are looked up in that file, a ``cfg`` it cannot decide
is treated as on, a name is matched across files by its last segments), so a miss costs a false
alarm, never a bypass; the exceptions are the declared gaps.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUST = ROOT / "rust"

# The helper itself is the one place that touches the environment and `Command` on purpose.
HELPER = "rust/ds-golden/src/hermetic.rs"

FAMILIES = ("DS_", "GIT_", "DREAM_STUDIO_", "CLAUDE")

# Crates whose `src/` is test support from top to bottom.
TEST_SUPPORT_CRATES = ("ds-golden",)

# (file, "<call>:<name>") -> (how many times, why a test may do this directly). `<call>` is var,
# var_os, set_var, remove_var, `env!` or `option_env!`; `<name>` is the variable, `<non-literal>`
# for a name held in a variable. A raw `Command::new` is the key `spawn`, a listing of the whole
# environment `vars:*`, a re-export of the std items `reexport`.
SANCTIONED: dict[tuple[str, str], tuple[int, str]] = {
    (
        "rust/ds-checks/tests/main_ci_parity.rs",
        "var:DS_MAIN_CI_CHILD",
    ): (
        2,
        "the child side of a test binary that is its own child (one read per behaviour it has): "
        "the parent names the behaviour through this variable (set on the command, not "
        "inherited), and the child reads it.",
    ),
    (
        "rust/ds-native/tests/contain.rs",
        "var:DS_NATIVE_CHILD",
    ): (
        1,
        "the child side of a test binary that is its own child; the parent sets it on the command.",
    ),
    (
        "rust/ds-native/tests/contain.rs",
        "var:DS_NATIVE_MARKER",
    ): (1, "the marker file the parent names for the child, set on the command."),
    (
        "rust/ds-doors/tests/cli_grammar.rs",
        "set_var:DS_ACTIVE_TASK_PATH",
    ): (
        1,
        "the test is about this variable: the door must decline when it is set. The scrub runs "
        "first (`pin_environment`), so only this deliberate setting is ever in the process.",
    ),
    (
        "rust/ds-doors/tests/cli_grammar.rs",
        "remove_var:DS_ACTIVE_TASK_PATH",
    ): (1, "undoes the deliberate setting above."),
    (
        "rust/ds-doors/tests/launched_run.rs",
        "set_var:DS_RUN_ID",
    ): (
        1,
        "the test is about this variable: a door must decline inside a launched run. The scrub "
        "runs first (`port_env` pins the environment), so only this deliberate setting is ever in "
        "the process, and this test binary has no other test to leak it into.",
    ),
    (
        "rust/ds-doors/tests/launched_run.rs",
        "remove_var:DS_RUN_ID",
    ): (1, "undoes the deliberate setting above."),
    (
        "rust/ds-kernel-spark/src/spark/probe.rs",
        "var:DS_SPARK_REQUIRE_WITNESS",
    ): (
        1,
        "the switch that turns a skipped concurrency witness into a failure: the SPARK workflow "
        "sets it on the job, and a run without it may skip only where the core cannot be "
        "observed. It is a test-side flag read once by `witness_required`, and the crate is its "
        "own workspace root outside `cargo test --workspace`.",
    ),
    (
        "rust/ds-kernel-spark/tests/abi.rs",
        "var:DS_SPARK_REQUIRE_WITNESS",
    ): (
        1,
        "the same switch for the scaling check: a runner with too few cores fails when the "
        "workflow requires the check, and skips otherwise. Read once by `scaling_required`.",
    ),
    (
        "rust/ds-kernel-spark/build.rs",
        "var_os:DS_SPARK_TOOLCHAIN",
    ): (
        1,
        "a build script's own configuration: where the optional Ada toolchain lives, read only "
        "with the `ada` feature on, and declared to cargo with rerun-if-env-changed. The crate "
        "is its own workspace root and is not part of `cargo test --workspace`.",
    ),
    (
        "rust/ds-kernel-spark/build.rs",
        "var_os:DS_GPRBUILD",
    ): (1, "the optional explicit gprbuild path of the same build script; see DS_SPARK_TOOLCHAIN."),
    (
        "rust/ds-kernel-spark/build.rs",
        "spawn",
    ): (
        4,
        "the build script runs the Ada toolchain it found (gprbuild, gcc, the binutils); a build "
        "script has no dev-dependency on ds_golden and its children take the build's environment "
        "on purpose (the toolchain's own variables).",
    ),
    (
        "rust/ds-cli/tests/release_flow.rs",
        "var_os:<non-literal>",
    ): (
        1,
        "the one call site that copies a fixed list of OS essentials (SYSTEMROOT, TEMP ...) into "
        "an otherwise empty environment, none of them in the polluted families.",
    ),
}

ENV_FNS = frozenset({"var", "var_os", "set_var", "remove_var"})
ENV_LISTS = frozenset({"vars", "vars_os"})
COMPILE_TIME_MACROS = frozenset({"env", "option_env"})
# Paths that start with these are relative to the module tree, which this scan flattens: every
# `use`, `type` and `mod` of a file applies to all of it, so `crate::X`, `self::X`, `super::X`
# and `Self::X` are looked up as `X`.
RELATIVE = frozenset({"crate", "self", "super", "Self", "$crate"})
# C functions that read or change the environment or start a process (libc is in Cargo.lock).
LIBC_RISKY = frozenset(
    {
        "system",
        "popen",
        "getenv",
        "secure_getenv",
        "setenv",
        "unsetenv",
        "putenv",
        "clearenv",
        "execv",
        "execvp",
        "execve",
        "execvpe",
        "execl",
        "execlp",
        "execle",
        "posix_spawn",
        "posix_spawnp",
        "fork",
        "syscall",  # syscall(SYS_execve, ..) starts a process without naming exec
    }
)
# Windows process creation, from `windows-sys` / `windows` / `winapi` (ds-native and ds-spool depend
# on windows-sys; ds-native enables Win32_System_Threading). Matched on the last path segment, so
# a bare name from a glob import or a locally declared `extern` function is caught too.
WIN_SPAWN = frozenset(
    {
        "CreateProcessA",
        "CreateProcessW",
        "CreateProcessAsUserA",
        "CreateProcessAsUserW",
        "CreateProcessWithLogonW",
        "CreateProcessWithTokenW",
        "ShellExecuteA",
        "ShellExecuteW",
        "ShellExecuteExA",
        "ShellExecuteExW",
        "WinExec",
    }
)
# Crates that start processes on their own; none is in Cargo.lock, so one appearing in a
# Cargo.toml is a new way to spawn that this scan does not read the calls of.
SPAWN_CRATES = frozenset(
    {
        "assert_cmd",
        "duct",
        "xshell",
        "cmd_lib",
        "subprocess",
        "async-process",
        "command-group",
        "escargot",
        "rexpect",
        "expectrl",
        "tokio-process",
        "shared_child",
    }
)

Token = tuple[str, str]  # (kind, text): id, str, chr, life, num, p

_IDENT = re.compile(r"(?:r#)?[^\W\d]\w*")
_NUM = re.compile(r"\d[\w]*(?:\.\d\w*)?")
_RAW_STR = re.compile(r'(?:b|c)?r(#*)"')
_STR = re.compile(r'(?:b|c)?"')


def tokenize(text: str) -> tuple[list[Token], list[str]]:
    """Rust ``text`` as tokens, and the doc-comment runs it holds (for the doctests in them).

    Comments produce no token. A string or char literal is one token whose text is its content,
    raw strings included, so code inside a string is data and never scanned as code. A macro
    metavariable ``$name`` is one identifier token, ``$name``.
    """
    tokens: list[Token] = []
    docs: list[str] = []
    pending_doc: list[str] = []

    def emit(kind: str, value: str) -> None:
        if pending_doc:
            docs.append("\n".join(pending_doc))
            pending_doc.clear()
        tokens.append((kind, value))

    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
            continue
        two = text[i : i + 2]
        if two == "//":
            end = text.find("\n", i)
            end = n if end < 0 else end
            line = text[i:end]
            if line.startswith(("///", "//!")) and not line.startswith("////"):
                pending_doc.append(line[3:].removeprefix(" ").rstrip("\r"))
            i = end
            continue
        if two == "/*":
            depth, j = 1, i + 2
            while j < n and depth:
                if text[j : j + 2] == "/*":
                    depth += 1
                    j += 2
                elif text[j : j + 2] == "*/":
                    depth -= 1
                    j += 2
                else:
                    j += 1
            body = text[i + 2 : j - 2]
            if text.startswith(("/**", "/*!"), i) and not text.startswith(("/***", "/**/"), i):
                pending_doc.append(
                    "\n".join(re.sub(r"^\s*\*\s?", "", ln) for ln in body[1:].split("\n"))
                )
            i = j
            continue
        raw = _RAW_STR.match(text, i)
        if raw:
            hashes = raw.group(1)
            end = text.find('"' + hashes, raw.end())
            stop = n if end < 0 else end
            emit("str", text[raw.end() : stop])
            i = n if end < 0 else end + 1 + len(hashes)
            continue
        if _STR.match(text, i):
            j = text.index('"', i) + 1
            start = j
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            emit("str", text[start:j])
            i = j + 1
            continue
        if c == "'" or text.startswith("b'", i):
            q = i if c == "'" else i + 1
            if text[q + 1 : q + 2] == "\\":
                end = text.find("'", q + 3)
                end = n - 1 if end < 0 else end
                emit("chr", text[q + 1 : end])
                i = end + 1
            elif text[q + 2 : q + 3] == "'":
                emit("chr", text[q + 1])
                i = q + 3
            else:
                m = _IDENT.match(text, q + 1)
                emit("life", m.group(0) if m else "")
                i = m.end() if m else q + 1
            continue
        if c == "$":
            m = _IDENT.match(text, i + 1)
            if m:
                emit("id", "$" + m.group(0))
                i = m.end()
                continue
        m = _IDENT.match(text, i)
        if m:
            emit("id", m.group(0).removeprefix("r#"))
            i = m.end()
            continue
        m = _NUM.match(text, i) if c.isdigit() else None
        if m:
            emit("num", m.group(0))
            i = m.end()
            continue
        if two in ("::", "->", "=>"):
            emit("p", two)
            i += 2
            continue
        emit("p", c)
        i += 1
    if pending_doc:
        docs.append("\n".join(pending_doc))
    return tokens, docs


OPENERS = {"(": ")", "[": "]", "{": "}"}


def close_of(tokens: list[Token], i: int) -> int:
    """Index of the bracket that closes the one at ``i`` (the last token if unbalanced)."""
    depth = 0
    for j in range(i, len(tokens)):
        kind, text = tokens[j]
        if kind != "p":
            continue
        if text in OPENERS:
            depth += 1
        elif text in OPENERS.values():
            depth -= 1
            if depth == 0:
                return j
    return len(tokens) - 1


def is_p(tokens: list[Token], i: int, text: str) -> bool:
    return 0 <= i < len(tokens) and tokens[i] == ("p", text)


def is_id(tokens: list[Token], i: int, text: str | None = None) -> bool:
    return 0 <= i < len(tokens) and tokens[i][0] == "id" and text in (None, tokens[i][1])


def is_opener(tokens: list[Token], i: int) -> bool:
    return 0 <= i < len(tokens) and tokens[i][0] == "p" and tokens[i][1] in OPENERS


# ----------------------------------------------------------------------------- name resolution


class Imports:
    """What a file's ``use`` declarations, ``type`` aliases, ``extern crate``s and ``mod``s name."""

    def __init__(self) -> None:
        self.aliases: dict[str, list[tuple[str, ...]]] = {}
        self.globs: list[tuple[str, ...]] = []
        self.mods: set[str] = set()
        self.public: list[tuple[str, ...]] = []  # `pub use` leaves and globs
        self.public_aliases: list[tuple[str, tuple[str, ...]]] = (
            []
        )  # `pub use .. as N`, `pub type N`
        self.use_spans: list[tuple[int, int]] = []

    def add(self, alias: str, path: tuple[str, ...], pub: bool = False) -> None:
        if alias != "_" and path:
            self.aliases.setdefault(alias, []).append(path)
            if pub:
                self.public_aliases.append((alias, path))

    def expand(self, segs: tuple[str, ...], depth: int = 0) -> list[tuple[str, ...]]:
        """Every full path ``segs`` can name once its first segment is looked up: module-relative
        prefixes dropped, aliases followed, the names of this file's modules dropped."""
        while segs and segs[0] in RELATIVE:
            segs = segs[1:]
        if not segs or depth >= 8:
            return [segs]
        if segs[0] in self.aliases:
            out: list[tuple[str, ...]] = []
            for target in self.aliases[segs[0]]:
                if target == segs[:1]:
                    continue
                out.extend(full + segs[1:] for full in self.expand(target, depth + 1))
            return out or [segs]
        if len(segs) > 1 and segs[0] in self.mods:
            return self.expand(segs[1:], depth + 1)
        return [segs]

    def glob_of(self, names: set[str]) -> bool:
        """Does a glob import bring the items of a module called one of ``names`` into scope?"""
        return any(full[-1:] and full[-1] in names for g in self.globs for full in self.expand(g))


def parse_use_tree(tokens: list[Token], i: int, prefix: tuple[str, ...], imp: Imports, pub: bool):
    """Read one use tree at ``i``; return the index after it."""
    segs = prefix
    if is_p(tokens, i, "::"):
        i += 1
    while i < len(tokens):
        kind, text = tokens[i]
        if (kind, text) == ("p", "{"):
            i += 1
            while i < len(tokens) and not is_p(tokens, i, "}"):
                i = parse_use_tree(tokens, i, segs, imp, pub)
                if is_p(tokens, i, ","):
                    i += 1
            return i + 1
        if (kind, text) == ("p", "*"):
            imp.globs.append(segs)
            if pub:
                imp.public.append(segs)
            return i + 1
        if kind != "id":
            return i
        i += 1
        if is_p(tokens, i, "::"):
            segs = segs + (text,)
            i += 1
            continue
        path = segs if text == "self" else segs + (text,)
        alias = path[-1] if path else ""
        if is_id(tokens, i, "as") and i + 1 < len(tokens):
            alias = tokens[i + 1][1]
            i += 2
        imp.add(alias, path, pub)
        if pub:
            imp.public.append(path)
        return i
    return i


def is_pub_before(tokens: list[Token], i: int) -> bool:
    """Is the item at ``i`` preceded by ``pub`` or ``pub(..)``?"""
    return is_id(tokens, i - 1, "pub") or (
        is_p(tokens, i - 1, ")") and any(is_id(tokens, k, "pub") for k in range(i - 5, i))
    )


def read_imports(tokens: list[Token]) -> Imports:
    imp = Imports()
    for i, (kind, text) in enumerate(tokens):
        if kind != "id":
            continue
        if text == "use" and not (i and tokens[i - 1] == ("p", ".")):
            end = parse_use_tree(tokens, i + 1, (), imp, is_pub_before(tokens, i))
            imp.use_spans.append((i, end))
        elif text == "extern" and is_id(tokens, i + 1, "crate") and is_id(tokens, i + 3, "as"):
            imp.add(tokens[i + 4][1] if i + 4 < len(tokens) else "", (tokens[i + 2][1],))
        elif (
            text == "mod"
            and is_id(tokens, i + 1)
            and tokens[i + 2 : i + 3]
            in (
                [("p", "{")],
                [("p", ";")],
            )
        ):
            imp.mods.add(tokens[i + 1][1])
        elif text == "type" and tokens[i - 1 : i] != [("p", ".")]:
            j = i + 2 if is_id(tokens, i + 1) else i
            if is_p(tokens, j, "<"):
                j = close_angle(tokens, j) + 1
            if is_p(tokens, j, "=") and j > i:
                segs, _ = read_path(tokens, j + 1)
                imp.add(tokens[i + 1][1], tuple(segs), is_pub_before(tokens, i))
    return imp


def close_angle(tokens: list[Token], i: int) -> int:
    """Index of the ``>`` that closes the ``<`` at ``i`` (the last token if unbalanced)."""
    depth = 0
    for j in range(i, len(tokens)):
        if tokens[j] == ("p", "<"):
            depth += 1
        elif tokens[j] == ("p", ">"):
            depth -= 1
            if depth == 0:
                return j
    return len(tokens) - 1


def read_path(tokens: list[Token], i: int) -> tuple[list[str], int]:
    """The ``a::b::<T>::c`` path at ``i``: its segments (generics dropped) and the next index."""
    segs: list[str] = []
    if is_p(tokens, i, "::"):
        i += 1
    while is_id(tokens, i):
        segs.append(tokens[i][1])
        i += 1
        while is_p(tokens, i, "::") and is_p(tokens, i + 1, "<"):
            i = close_angle(tokens, i + 1) + 1
        if is_p(tokens, i, "::") and is_id(tokens, i + 1):
            i += 1
            continue
        break
    return segs, i


# An expression or type can start here; `<` after an identifier, `)` or a literal is a generic
# bracket or a comparison instead.
_QUALIFIED_AFTER = {"=", "(", ",", "{", ";", "=>", ":", "&", "!", "|", "[", "}", "return"}


def qualified_prefix(tokens: list[Token], i: int) -> tuple[list[str], int] | None:
    """For ``<T as Trait>::`` or ``<T>::`` at ``i`` the segments of ``T`` and the index after
    the ``::``; ``None`` if this is not one."""
    prev = tokens[i - 1] if i else ("p", ";")
    if not (prev[1] in _QUALIFIED_AFTER and prev[0] in ("p", "id")):
        return None
    segs, j = read_path(tokens, i + 1)
    if not segs:
        return None
    if is_id(tokens, j, "as"):
        _, j = read_path(tokens, j + 1)
    if is_p(tokens, j, ">") and is_p(tokens, j + 1, "::"):
        return segs, j + 2
    return None


def literal_arg(tokens: list[Token], open_at: int) -> str | None:
    """The string literal that is the whole first argument of the call opening at ``open_at``.

    A literal with a backslash is not one: ``"\\x44S_X"`` is ``DS_X`` and a prefix check on the
    source text would not see it."""
    if (
        is_p(tokens, open_at, "(")
        and open_at + 2 < len(tokens)
        and tokens[open_at + 1][0] == "str"
        and "\\" not in tokens[open_at + 1][1]
        and tokens[open_at + 2][0] == "p"
        and tokens[open_at + 2][1] in (",", ")")
    ):
        return tokens[open_at + 1][1]
    return None


def in_families(name: str) -> bool:
    return name.upper().startswith(FAMILIES)


class Index:
    """What the whole tree exports, so a name in one file is understood in another: the names a
    ``pub use`` or ``pub type`` gives the guarded std items, and the macros whose bodies read the
    environment or start a process (an invocation is a use)."""

    def __init__(self) -> None:
        self.cmd_names: set[str] = set()
        self.env_names: set[str] = set()
        self.envfn_names: dict[str, str] = {}
        self.macros: dict[str, list[tuple[Path, tuple[int, int], Counter[str]]]] = {}
        self.sources: dict[Path, Source] = {}

    def source(self, path: Path) -> Source:
        if path not in self.sources:
            self.sources[path] = Source(path)
        return self.sources[path]

    def register(self, source: Source) -> None:
        for alias, path in source.imp.public_aliases:
            for full in source.imp.expand(path):
                if full[-2:] == ("process", "Command"):
                    self.cmd_names.add(alias)
                elif full[-1:] == ("env",):
                    self.env_names.add(alias)
                elif full[-2:-1] == ("env",) and full[-1] in ENV_FNS | ENV_LISTS:
                    self.envfn_names[alias] = full[-1]


class Source:
    """One Rust file: its tokens, doc comments and imports."""

    def __init__(self, path: Path | None, text: str | None = None) -> None:
        if text is None:
            text = path.read_text(encoding="utf-8")
        self.path = path
        self.tokens, self.docs = tokenize(text)
        self.imp = read_imports(self.tokens)


def classify(path: tuple[str, ...], imp: Imports, idx: Index) -> str | None:
    """What a resolved path names: ``env:<fn>``, ``spawn``, ``libc:<fn>`` or ``None``."""
    if not path:
        return None
    last = path[-1]
    prev = path[-2] if len(path) > 1 else ""
    if last in ENV_FNS | ENV_LISTS and (
        prev == "env"
        or prev in idx.env_names
        or prev.startswith("$")
        or (len(path) == 1 and imp.glob_of({"env"} | idx.env_names))
    ):
        return f"env:{last}"
    if prev == "env" and last.startswith("$"):  # std::env::$f, a function chosen by a macro
        return "env:var"
    if last in idx.envfn_names:
        return f"env:{idx.envfn_names[last]}"
    if last == "new" and (
        (prev == "Command" and (len(path) == 2 or path[-3] == "process"))
        or prev in idx.cmd_names
        or (prev.startswith("$") and prev != "$crate")
    ):
        return "spawn"
    if last in WIN_SPAWN:
        return f"winapi:{last}"
    if last in LIBC_RISKY and (prev == "libc" or (len(path) == 1 and imp.glob_of({"libc"}))):
        return f"libc:{last}"
    return None


def is_guarded_item(full: tuple[str, ...]) -> bool:
    """Does the path name ``std::env``, ``std::process``, ``Command`` or an env function?"""
    return (
        full[-1:] in (("env",), ("process",))
        or full[-2:] == ("process", "Command")
        or (full[-2:-1] == ("env",) and full[-1] in ENV_FNS | ENV_LISTS)
    )


def reexports(imp: Imports) -> int:
    """How many ``pub use`` items hand the guarded std items on to other modules, which would
    then reach them under a name this scan cannot see."""
    return sum(any(is_guarded_item(full) for full in imp.expand(path)) for path in imp.public)


def scan_tokens(
    tokens: list[Token],
    indices: list[int],
    imp: Imports,
    idx: Index | None = None,
    here: tuple[Path | None, set[int]] | None = None,
) -> Counter[str]:
    """The findings in the tokens at ``indices`` (resolved against ``imp`` and ``idx``).

    ``here`` is the (file, scanned token indices) these tokens are, so an invocation of a macro
    defined in the scanned part is not counted a second time."""
    idx = idx or Index()
    found: Counter[str] = Counter()
    skip = [False] * len(tokens)
    for a, b in imp.use_spans:
        for k in range(a, min(b, len(tokens))):
            skip[k] = True
    covered: set[int] = set()
    for i in indices:
        if i in covered or skip[i]:
            continue
        kind, text = tokens[i]
        prefix: list[str] = []
        start = i
        if (kind, text) == ("p", "<"):
            q = qualified_prefix(tokens, i)
            if q is None:
                continue
            prefix, start = q
        elif kind != "id" and (kind, text) != ("p", "::"):
            continue
        elif tokens[i - 1 : i] == [("p", ".")] or (
            i and tokens[i - 1] == ("p", "::") and kind == "id"
        ):
            continue
        segs, j = read_path(tokens, start)
        if not segs:
            continue
        covered.update(range(i, j))
        full_segs = tuple(prefix) + tuple(segs)
        expansions = imp.expand(full_segs)
        # A macro: `env!("X")`, `std::env!(..)`, `oe!(..)` after `use std::option_env as oe`.
        if is_p(tokens, j, "!") and is_opener(tokens, j + 1):
            if any(f[-1:] and f[-1] in COMPILE_TIME_MACROS for f in expansions):
                name = literal_arg(tokens, j + 1)
                macro = next(f[-1] for f in expansions if f[-1:] and f[-1] in COMPILE_TIME_MACROS)
                if name is None:
                    found[f"{macro}!:<non-literal>"] += 1
                elif in_families(name):
                    found[f"{macro}!:{name}"] += 1
            for def_path, (a, _b), body in idx.macros.get(segs[-1], []):
                if here is not None and def_path == here[0] and a in here[1]:
                    continue  # defined in what is scanned: counted there
                found.update(body)
            continue
        for full in expansions:
            what = classify(full, imp, idx)
            if what is None:
                continue
            kind_, _, call = what.partition(":")
            if what == "spawn":
                found["spawn"] += 1
            elif kind_ in ("libc", "winapi"):
                found[what] += 1
            elif call in ENV_LISTS:
                found["vars:*"] += 1
            else:
                name = literal_arg(tokens, j)
                if name is None:
                    found[f"{call}:<non-literal>"] += 1
                elif in_families(name):
                    found[f"{call}:{name}"] += 1
            break
    return found


def macro_definitions(tokens: list[Token]) -> list[tuple[str, int, int]]:
    """``macro_rules! name { .. }``: (name, first body token, last body token + 1)."""
    out = []
    for i, tok in enumerate(tokens):
        if (
            tok == ("id", "macro_rules")
            and is_p(tokens, i + 1, "!")
            and is_id(tokens, i + 2)
            and is_opener(tokens, i + 3)
        ):
            out.append((tokens[i + 2][1], i + 4, close_of(tokens, i + 3)))
    return out


# ----------------------------------------------------------------------------- what is a test


def cfg_values(tokens: list[Token], i: int, test: bool) -> tuple[set[bool], int]:
    """The values a ``cfg`` predicate at ``i`` can take when ``test`` is ``test``; unknown names
    (a feature, a target) can be either. Returns the values and the index after the predicate."""
    kind, text = tokens[i]
    if kind == "id" and text in ("any", "all", "not") and is_p(tokens, i + 1, "("):
        j = i + 2
        parts: list[set[bool]] = []
        while j < len(tokens) and not is_p(tokens, j, ")"):
            vals, j = cfg_values(tokens, j, test)
            parts.append(vals)
            if is_p(tokens, j, ","):
                j += 1
        j += 1
        if text == "not":
            return ({not v for v in parts[0]} if parts else {True, False}), j
        can_true = any(True in p for p in parts) if text == "any" else all(True in p for p in parts)
        can_false = (
            all(False in p for p in parts) if text == "any" else any(False in p for p in parts)
        )
        return ({True} if can_true else set()) | ({False} if can_false else set()), j
    if kind == "id" and text == "test":
        return {test}, i + 1
    j = i + 1
    if is_p(tokens, j, "="):
        j += 2
    return {True, False}, j


def attr_gates_test(attr: list[Token]) -> bool:
    """Is the attribute (its tokens between the brackets) one that only a test build compiles?"""
    if not attr or attr[0][0] != "id":
        return False
    if attr[0][1] == "cfg" and len(attr) > 2:
        # Test-only means the predicate depends on `test`: `cfg(windows)` is production code that
        # a test build compiles too, `cfg(test)` and `cfg(any(test, feature = ..))` are not.
        on, off = cfg_values(attr, 2, True)[0], cfg_values(attr, 2, False)[0]
        return True in on and on != off
    if attr[0][1] == "cfg_attr" and len(attr) > 2:
        # `#[cfg_attr(test, test)]`: the attributes after the predicate apply when it holds.
        values, j = cfg_values(attr, 2, True)
        return True in values and any(attr_gates_test(a) for a in split_attrs(attr[j + 1 : -1]))
    path = [t for k, t in attr if k == "id"]
    return len(attr) == 2 * len(path) - 1 and path[-1] in ("test", "bench")


def split_attrs(tokens: list[Token]) -> list[list[Token]]:
    """The comma-separated attributes of a ``cfg_attr`` after its predicate."""
    out: list[list[Token]] = [[]]
    depth = 0
    for kind, text in tokens:
        if kind == "p" and text in OPENERS:
            depth += 1
        elif kind == "p" and text in OPENERS.values():
            depth -= 1
        if (kind, text) == ("p", ",") and depth == 0:
            out.append([])
        else:
            out[-1].append((kind, text))
    return [a for a in out if a]


def attr_path(attr: list[Token]) -> str | None:
    """The file of ``path = ".."`` in an attribute, also inside ``cfg_attr(.., path = "..")``."""
    for i, tok in enumerate(attr):
        if tok == ("id", "path") and attr[i + 1 : i + 2] == [("p", "=")] and attr[i + 2 : i + 3]:
            if attr[i + 2][0] == "str":
                return attr[i + 2][1]
    return None


def item_end(tokens: list[Token], i: int) -> int:
    """The index just past the item or statement that starts at ``i``."""
    j = i
    while j < len(tokens):
        kind, text = tokens[j]
        if kind == "p" and text in ("(", "["):
            j = close_of(tokens, j) + 1
        elif kind == "p" and text == "{":
            j = close_of(tokens, j) + 1
            if not is_id(tokens, j, "else"):
                return j
        elif kind == "p" and text == ";":
            return j + 1
        elif kind == "p" and text == "}":
            return j
        else:
            j += 1
    return j


def cfg_test_regions(tokens: list[Token]) -> list[tuple[int, int]] | None:
    """The token ranges only a test build compiles; ``None`` when the whole file is one."""
    regions: list[tuple[int, int]] = []
    i, n = 0, len(tokens)
    while i < n:
        if not is_p(tokens, i, "#"):
            i += 1
            continue
        inner = is_p(tokens, i + 1, "!")
        if (
            inner
            and is_p(tokens, i + 2, "[")
            and attr_gates_test(tokens[i + 3 : close_of(tokens, i + 2)])
        ):
            return None
        start, j, gated = i, i, False
        while is_p(tokens, j, "#") and is_p(tokens, j + 1, "["):
            end = close_of(tokens, j + 1)
            gated = gated or attr_gates_test(tokens[j + 2 : end])
            j = end + 1
        if j == i:
            i += 1
            continue
        if gated:
            end = item_end(tokens, j)
            regions.append((start, end))
            i = end
        else:
            i = j
    return regions


def indices_of(regions: list[tuple[int, int]] | None, count: int) -> list[int]:
    if regions is None:
        return list(range(count))
    return sorted({k for a, b in regions for k in range(a, min(b, count))})


def crate_dir_of(path: Path) -> Path | None:
    """The directory of the nearest ``Cargo.toml`` above ``path``."""
    for parent in path.parents:
        if (parent / "Cargo.toml").is_file():
            return parent
    return None


def path_expr(tokens: list[Token], i: int, crate_dir: Path | None) -> tuple[str | None, int]:
    """Evaluate a path expression made of literals, ``concat!`` and
    ``env!("CARGO_MANIFEST_DIR")`` at ``i``: its value (``None`` if it is anything else) and the
    index after it."""
    if i < len(tokens) and tokens[i][0] == "str":
        return tokens[i][1], i + 1
    if is_id(tokens, i) and is_p(tokens, i + 1, "!") and is_p(tokens, i + 2, "("):
        end = close_of(tokens, i + 2)
        name = tokens[i][1]
        if name == "env" and tokens[i + 3 : i + 4] == [("str", "CARGO_MANIFEST_DIR")] and crate_dir:
            return str(crate_dir), end + 1
        if name == "concat":
            parts, j = [], i + 3
            while j < end:
                value, j = path_expr(tokens, j, crate_dir)
                if value is None:
                    return None, end + 1
                parts.append(value)
                if is_p(tokens, j, ","):
                    j += 1
            return "".join(parts), end + 1
    return None, i + 1


def out_of_line_files(
    tokens: list[Token], indices: list[int], path: Path
) -> tuple[list[Path], int]:
    """Files a scanned unit pulls in (``mod x;`` also inside inline modules, ``#[path = ".."]``,
    ``include!(..)``) and how many ``include!`` arguments could not be evaluated."""
    wanted = sorted(set(indices))
    root_like = path.name in ("lib.rs", "main.rs", "mod.rs", "build.rs") or path.parent.name in (
        "tests",
        "examples",
        "benches",
    )
    base = path.parent if root_like else path.parent / path.stem
    inline = [
        (tokens[i + 1][1], i + 2, close_of(tokens, i + 2))
        for i in range(len(tokens))
        if tokens[i] == ("id", "mod") and is_id(tokens, i + 1) and is_p(tokens, i + 2, "{")
    ]
    crate_dir = crate_dir_of(path)
    out: list[Path] = []
    unresolved = 0
    pending: str | None = None
    for i in wanted:
        kind, text = tokens[i]
        if (kind, text) == ("p", "#") and is_p(tokens, i + 1, "["):
            found_path = attr_path(tokens[i + 2 : close_of(tokens, i + 1)])
            if found_path is not None:
                pending = found_path
        elif kind == "p" and text in (";", "{", "}"):
            pending = None
        elif (kind, text) == ("id", "mod") and is_id(tokens, i + 1) and is_p(tokens, i + 2, ";"):
            name = tokens[i + 1][1]
            directory = base.joinpath(*[m for m, a, b in inline if a < i < b])
            if pending is not None:
                out.extend([path.parent / pending, directory / pending])
            else:
                out.extend([directory / f"{name}.rs", directory / name / "mod.rs"])
            pending = None
        elif (kind, text) == ("id", "include") and is_p(tokens, i + 1, "!"):
            value, _ = (
                path_expr(tokens, i + 3, crate_dir) if is_p(tokens, i + 2, "(") else (None, 0)
            )
            if value is None:
                unresolved += 1
            else:
                out.append(path.parent / value)
    return [p.resolve() for p in out if p.is_file()], unresolved


# ----------------------------------------------------------------------------- doctests

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_INDENTED = re.compile(r"^( {4}|\t)")
RUN_AS_TEST = re.compile(r"(?:rust|should_panic|no_run|compile_fail|edition\d+|test_harness)")


def code_blocks(text: str) -> list[tuple[str, str]]:
    """The ``(info string, code)`` of every fenced (backticks or tildes, any length, indented up
    to three spaces) and indented code block of a Markdown ``text``."""
    lines = text.split("\n")
    blocks: list[tuple[str, str]] = []
    i, previous_blank = 0, True
    while i < len(lines):
        line = lines[i]
        m = _FENCE.match(line)
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            fence = m.group(1)
            closer = re.compile(
                r"^ {0,3}" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}\s*$"
            )
            body = []
            j = i + 1
            while j < len(lines) and not closer.match(lines[j]):
                body.append(lines[j])
                j += 1
            blocks.append((m.group(2).strip(), "\n".join(body)))
            i, previous_blank = j + 1, False
            continue
        if previous_blank and _INDENTED.match(line) and line.strip():
            body, j = [], i
            while j < len(lines) and (not lines[j].strip() or _INDENTED.match(lines[j])):
                body.append(_INDENTED.sub("", lines[j]))
                j += 1
            blocks.append(("", "\n".join(body)))
            i, previous_blank = j, True
            continue
        previous_blank = not line.strip()
        i += 1
    return blocks


def doctests(docs: list[str]) -> list[str]:
    """The code blocks in doc text that ``cargo test`` compiles as doctests."""
    out: list[str] = []
    for doc in docs:
        for info, code in code_blocks(doc):
            words = [w for w in re.split(r"[,\s]+", info) if w]
            if all(RUN_AS_TEST.fullmatch(w) for w in words):
                out.append("\n".join(re.sub(r"^\s*#( |$)", "", ln) for ln in code.split("\n")))
    return out


def unescape(text: str) -> str:
    """A Rust string literal's content with its escapes applied (enough for ``#[doc = ".."]``)."""
    simple = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "'": "'", "\\": "\\", "0": "\0"}
    return re.sub(
        r"\\(?:u\{([0-9a-fA-F]+)\}|x([0-9a-fA-F]{2})|(.))",
        lambda m: (
            chr(int(m.group(1) or m.group(2), 16))
            if m.group(1) or m.group(2)
            else simple.get(m.group(3), m.group(3))
        ),
        text,
    )


def attribute_docs(tokens: list[Token], path: Path) -> tuple[list[str], dict[Path, str], int]:
    """Doc text given as ``#[doc = ".."]`` (a literal or ``concat!`` of literals, also inside
    ``cfg_attr``), the files ``#![doc = include_str!(..)]`` pulls in, and how many of either could
    not be evaluated (``include_str!(concat!(env!("OUT_DIR"), ..))``)."""
    docs: list[str] = []
    files: dict[Path, str] = {}
    unresolved = 0
    crate_dir = crate_dir_of(path)
    for i, tok in enumerate(tokens):
        if tok != ("id", "doc") or not is_p(tokens, i + 1, "="):
            continue
        if not (is_p(tokens, i - 1, "[") or is_p(tokens, i - 1, ",")):
            continue
        if is_id(tokens, i + 2, "include_str") and is_p(tokens, i + 3, "!"):
            value, _ = path_expr(tokens, i + 5, crate_dir)
            if value is None:
                unresolved += 1
                continue
            target = (path.parent / value).resolve()
            if target.is_file():
                files[target] = target.read_text(encoding="utf-8")
            continue
        value, _ = path_expr(tokens, i + 2, crate_dir)
        if value is not None:
            docs.append(unescape(value))
        elif is_id(tokens, i + 2, "concat"):
            unresolved += 1
    return docs, files, unresolved


# ----------------------------------------------------------------------------- the units


def cargo_targets(crate: Path) -> list[Path]:
    """Source files a crate's manifest names for tests, benches, examples and the build script."""
    manifest = tomllib.loads((crate / "Cargo.toml").read_text(encoding="utf-8"))
    paths = [t["path"] for kind in ("test", "bench", "example") for t in manifest.get(kind, [])]
    build = manifest.get("package", {}).get("build")
    if isinstance(build, str):
        paths.append(build)
    return [(crate / p).resolve() for p in paths if (crate / p).is_file()]


def walk(top: Path):
    """``top``'s files and directories, never entering a build directory."""
    for dirpath, dirnames, filenames in os.walk(top):
        dirnames[:] = [d for d in dirnames if d not in ("target", ".git")]
        yield Path(dirpath), dirnames, filenames


def crate_dirs(root: Path) -> list[Path]:
    """Every crate under ``rust/`` (any depth), the workspace members and the path dependencies
    named by any manifest, wherever they live."""
    found: set[Path] = set()
    manifests = [d / "Cargo.toml" for d, _, files in walk(root / "rust") if "Cargo.toml" in files]
    for manifest in list(manifests):
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        found.add(manifest.parent.resolve())
        for pattern in data.get("workspace", {}).get("members", []):
            found.update(p.parent.resolve() for p in manifest.parent.glob(pattern + "/Cargo.toml"))
        tables = [data, *data.get("target", {}).values()]
        for table in tables:
            for section in ("dependencies", "dev-dependencies", "build-dependencies"):
                for spec in table.get(section, {}).values():
                    if isinstance(spec, dict) and "path" in spec:
                        target = (manifest.parent / spec["path"]).resolve()
                        if (target / "Cargo.toml").is_file():
                            found.add(target)
    return sorted(found)


class Layout:
    """Which files are compilation units, and how much of each is test code."""

    def __init__(self, root: Path) -> None:
        self.whole: set[Path] = set()  # every token is test code
        self.partial: set[Path] = set()  # only `cfg(test)` / `#[test]` parts are
        self.src: set[Path] = set()  # `src/` files: their doctests run too
        crates = crate_dirs(root)
        owned: set[Path] = set()
        for crate in crates:
            support = crate.name in TEST_SUPPORT_CRATES
            others = [c for c in crates if c != crate and crate in c.parents]
            for directory, dirnames, filenames in walk(crate):
                dirnames[:] = [d for d in dirnames if (directory / d) not in others]
                for name in filenames:
                    if not name.endswith(".rs"):
                        continue
                    path = (directory / name).resolve()
                    owned.add(path)
                    parts = path.relative_to(crate).parts
                    if parts[0] == "src":
                        self.src.add(path)
                        if support or name == "tests.rs" or "tests" in parts[1:-1]:
                            self.whole.add(path)
                        else:
                            self.partial.add(path)
                    else:
                        self.whole.add(path)
            self.whole.update(cargo_targets(crate))
        # A Rust file under rust/ that no crate owns is read as test code: nothing says it is not.
        for directory, _, filenames in walk(root / "rust"):
            for name in filenames:
                path = (directory / name).resolve()
                if name.endswith(".rs") and path not in owned:
                    self.whole.add(path)
        self.partial -= self.whole


def scan_unit(
    index: Index, path: Path, whole: bool, is_src: bool
) -> tuple[Counter[str], list[Path], dict[Path, Counter[str]]]:
    """Findings in one file, the files it pulls in, and findings in documents it includes."""
    source = index.source(path)
    tokens = source.tokens
    regions = None if whole else cfg_test_regions(tokens)
    indices = indices_of(regions, len(tokens))
    found = scan_tokens(tokens, indices, source.imp, index, (path, set(indices)))
    if regions is None:
        found["reexport"] += reexports(source.imp)
    pulled, unresolved = out_of_line_files(tokens, indices, path)
    if unresolved:
        found["include!:<unresolved>"] += unresolved
    extra: dict[Path, Counter[str]] = {}
    if is_src:
        attr_docs, included, unresolved_docs = attribute_docs(tokens, path)
        if unresolved_docs:
            found["doc:<unresolved>"] += unresolved_docs
        for block in doctests(source.docs + attr_docs):
            found.update(snippet_findings(block, index))
        for target, text in included.items():
            counter: Counter[str] = Counter()
            for block in doctests([text]):
                counter.update(snippet_findings(block, index))
            if counter:
                extra[target] = counter
    return +found, pulled, extra


def snippet_findings(code: str, index: Index) -> Counter[str]:
    snippet = Source(None, code)
    return scan_tokens(snippet.tokens, list(range(len(snippet.tokens))), snippet.imp, index)


def display(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def scan(root: Path = ROOT) -> dict[str, Counter[str]]:
    """Findings per file, as ``{relative path: {key: count}}``, over every compilation unit."""
    root = root.resolve()
    layout = Layout(root)
    index = Index()
    everything = sorted(layout.whole | layout.partial)
    for path in everything:
        index.register(index.source(path))
    for path in everything:
        source = index.source(path)
        for name, a, b in macro_definitions(source.tokens):
            body = scan_tokens(source.tokens, list(range(a, b)), source.imp, index)
            if body:
                index.macros.setdefault(name, []).append((path, (a, b), body))
    results: dict[Path, Counter[str]] = {}
    scanned_whole: dict[Path, bool] = {}
    queue = list(everything)
    while queue:
        path = queue.pop(0)
        whole = path in layout.whole
        if path in scanned_whole and (scanned_whole[path] or not whole):
            continue
        found, pulled, extra = scan_unit(index, path, whole, path in layout.src)
        results[path] = found
        scanned_whole[path] = whole
        for target, counter in extra.items():
            results.setdefault(target, Counter()).update(counter)
        for target in pulled:
            if target not in layout.whole:
                layout.whole.add(target)
                queue.append(target)
    seen: dict[str, Counter[str]] = {}
    for path, found in results.items():
        name = display(path, root)
        if name != HELPER and found:
            seen[name] = found
    return seen


def spawn_crate_uses(root: Path = ROOT) -> list[str]:
    """Manifests that depend on a crate that starts processes by itself (renames included)."""
    uses: list[str] = []
    for crate in crate_dirs(root):
        data = tomllib.loads((crate / "Cargo.toml").read_text(encoding="utf-8"))
        for table in [data, *data.get("target", {}).values()]:
            for section in ("dependencies", "dev-dependencies", "build-dependencies"):
                for name, spec in table.get(section, {}).items():
                    real = spec.get("package", name) if isinstance(spec, dict) else name
                    if real in SPAWN_CRATES or name in SPAWN_CRATES:
                        uses.append(f"{display(crate / 'Cargo.toml', root.resolve())}: {real}")
    return sorted(set(uses))


def violations(seen: dict[str, Counter[str]], sanctioned=None) -> list[str]:
    """Every use ``seen`` holds beyond what ``sanctioned`` allows, as readable lines."""
    sanctioned = SANCTIONED if sanctioned is None else sanctioned
    out = []
    for rel, found in sorted(seen.items()):
        for key, count in sorted(found.items()):
            allowed = sanctioned.get((rel, key), (0, ""))[0]
            if count > allowed:
                out.append(
                    f"{rel}: {key} x{count}" + (f" (sanctioned: {allowed})" if allowed else "")
                )
    return out


def stale(seen: dict[str, Counter[str]], sanctioned=None) -> list[str]:
    """Sanctioned entries whose count is not what ``seen`` holds."""
    sanctioned = SANCTIONED if sanctioned is None else sanctioned
    return [
        f"{rel}: {key} sanctioned x{count}, found x{seen.get(rel, Counter()).get(key, 0)}"
        for (rel, key), (count, _) in sanctioned.items()
        if seen.get(rel, Counter()).get(key, 0) != count
    ]


def findings(text: str) -> Counter[str]:
    """What in the Rust ``text`` (all of it test code) reaches the inherited environment."""
    source = Source(None, text)
    return scan_tokens(source.tokens, list(range(len(source.tokens))), source.imp)


# ----------------------------------------------------------------------------- the guard


def test_no_rust_test_reads_ds_env_outside_the_helper():
    seen = scan()
    assert (RUST / "ds-golden/src/hermetic.rs").is_file(), "the helper moved: update HELPER"
    found = violations(seen)
    assert not found, (
        "These Rust test sources reach the developer's environment directly. Start processes "
        "with ds_golden::hermetic::command (or clean_command), read an input with "
        "ds_golden::hermetic::input (add it to INPUTS with its reason), or, when the direct use "
        "is deliberate, add the (file, call) pair and its count to SANCTIONED here with the "
        "reason:\n  " + "\n  ".join(found)
    )


def test_every_sanctioned_use_still_exists():
    found = stale(scan())
    assert not found, (
        "SANCTIONED entries nothing matches any more, or that match a different number of "
        "times; correct them:\n  " + "\n  ".join(found)
    )


def test_every_input_the_helper_lists_has_a_reason_and_is_in_a_polluted_family():
    text = (ROOT / HELPER).read_text(encoding="utf-8")
    block = text[text.index("pub const INPUTS") : text.index("/// Does `name` belong")]
    names = re.findall(r'^\s*"((?:DS_|GIT_|DREAM_STUDIO_|CLAUDE)[A-Z_]*)",', block, re.M)
    assert names, "INPUTS not found"
    assert all(in_families(n) for n in names)


# The scanner itself, on text, so a regression in it cannot hide a real violation.
SPELLINGS = [
    # (what the spelling is, the Rust, the findings it must produce)
    ("plain std path", 'let v = std::env::var("DS_PYTHON");', {"var:DS_PYTHON": 1}),
    ("env module", 'let v = env::var_os("GIT_DIR");', {"var_os:GIT_DIR": 1}),
    (
        "lower-cased family",
        'std::env::var("dream_studio_home").ok()',
        {"var:dream_studio_home": 1},
    ),
    ("CLAUDE family", 'let v = std::env::var("CLAUDE_CODE");', {"var:CLAUDE_CODE": 1}),
    (
        "set_var",
        'std::env::set_var("DS_ACTIVE_TASK_PATH", "x");',
        {"set_var:DS_ACTIVE_TASK_PATH": 1},
    ),
    ("remove_var", 'std::env::remove_var("GIT_INDEX_FILE");', {"remove_var:GIT_INDEX_FILE": 1}),
    ("name in a variable", "let v = std::env::var_os(name);", {"var_os:<non-literal>": 1}),
    ("whole environment", "let all = std::env::vars_os();", {"vars:*": 1}),
    ("whole environment, strings", "let all = std::env::vars();", {"vars:*": 1}),
    ("bare Command", 'let c = Command::new("git");', {"spawn": 1}),
    ("qualified Command", 'let c = std::process::Command::new("git");', {"spawn": 1}),
    (
        "imported fn",
        'use std::env::var;\nfn t() { let v = var("DS_X"); }',
        {"var:DS_X": 1},
    ),
    (
        "imported fn, renamed",
        'use std::env::var as get;\nfn t() { get("GIT_DIR"); }',
        {"var:GIT_DIR": 1},
    ),
    (
        "module alias",
        'use std::env as e;\nfn t() { e::var("DS_X"); }',
        {"var:DS_X": 1},
    ),
    (
        "module alias through self",
        'use std::{env::{self as e, var_os}, fs};\nfn t() { e::set_var("DS_X", "1"); var_os(k); }',
        {"set_var:DS_X": 1, "var_os:<non-literal>": 1},
    ),
    (
        "glob import",
        'use std::env::*;\nfn t() { var_os("CLAUDECODE"); }',
        {"var_os:CLAUDECODE": 1},
    ),
    ("imported listing", "use std::env::vars;\nfn t() { vars(); }", {"vars:*": 1}),
    (
        "renamed Command",
        'use std::process::Command as C;\nfn t() { C::new("git"); }',
        {"spawn": 1},
    ),
    (
        "process module alias",
        'use std::process as p;\nfn t() { p::Command::new("git"); }',
        {"spawn": 1},
    ),
    (
        "type alias",
        'type C = std::process::Command;\nfn t() { C::new("git"); }',
        {"spawn": 1},
    ),
    (
        "type alias of an alias",
        'use std::process::Command;\ntype C = Command;\ntype D = C;\nfn t() { D::new("g"); }',
        {"spawn": 1},
    ),
    ("qualified path", 'let c = <std::process::Command>::new("git");', {"spawn": 1}),
    (
        "qualified path through an alias",
        'use std::process::Command as C;\nfn t() { <C>::new("git"); }',
        {"spawn": 1},
    ),
    ("fn pointer", "let f = std::env::var;", {"var:<non-literal>": 1}),
    (
        "fn pointer through an import",
        "use std::env::var_os;\nfn t() { let f = var_os; ids.map(var_os); }",
        {"var_os:<non-literal>": 2},
    ),
    (
        "extern crate rename",
        'extern crate std as s;\nfn t() { s::env::var("DS_X"); }',
        {"var:DS_X": 1},
    ),
    ("leading colons", 'fn t() { ::std::env::var("GIT_DIR"); }', {"var:GIT_DIR": 1}),
    ("turbofish", 'fn t() { std::env::var::<>("DS_X"); }', {"var:DS_X": 1}),
    (
        "split over lines and comments",
        'fn t() { std ::\n env /* x */ ::\n var ( "DS_X" ) }',
        {"var:DS_X": 1},
    ),
    ("raw identifier", 'fn t() { std::env::r#var("DS_X"); }', {"var:DS_X": 1}),
    ("compile-time read", 'const A: &str = env!("DS_X");', {"env!:DS_X": 1}),
    (
        "optional compile-time read",
        'const A: Option<&str> = option_env!("CLAUDE_CODE");',
        {"option_env!:CLAUDE_CODE": 1},
    ),
    (
        "qualified compile-time read",
        'const A: &str = std::env!("GIT_DIR");',
        {"env!:GIT_DIR": 1},
    ),
    (
        "compile-time read by a built name",
        'const A: &str = env!(concat!("DS_", "X"));',
        {"env!:<non-literal>": 1},
    ),
    (
        "name in a macro argument",
        "macro_rules! m { ($n:expr) => { std::env::var($n) }; }",
        {"var:<non-literal>": 1},
    ),
    (
        "two reads are two findings",
        'fn t() { env::var("DS_X"); env::var("DS_X"); }',
        {"var:DS_X": 2},
    ),
    # -- module-relative paths: crate::, self::, super:: are looked up in this file's names
    (
        "super:: path to an imported Command",
        'use std::process::Command;\nmod inner { pub fn f() { super::Command::new("g"); } }',
        {"spawn": 1},
    ),
    (
        "crate:: path to an imported Command",
        'use std::process::Command;\nmod inner { pub fn f() { crate::Command::new("g"); } }',
        {"spawn": 1},
    ),
    (
        "crate:: path to an aliased Command",
        'use std::process::Command as C;\nmod inner { pub fn f() { crate::C::new("g"); } }',
        {"spawn": 1},
    ),
    (
        "self:: path to a type alias",
        'type C = std::process::Command;\nfn t() { self::C::new("g"); }',
        {"spawn": 1},
    ),
    (
        "super:: path to an aliased env module",
        'use std::env as e;\nmod m { pub fn f() { super::e::var("DS_X"); } }',
        {"var:DS_X": 1},
    ),
    (
        "crate:: path to an aliased env function",
        'use std::env::var as v;\nmod m { pub fn f() { crate::v("DS_X"); } }',
        {"var:DS_X": 1},
    ),
    (
        "super:: path to an imported env function",
        'use std::env::var;\nmod m { pub fn f() { super::var("DS_X"); } }',
        {"var:DS_X": 1},
    ),
    (
        "a nested module that glob-imports its parent",
        'use std::env;\nmod inner { use super::*; pub fn f() { env::var("DS_X"); } }',
        {"var:DS_X": 1},
    ),
    # -- import chains and modules
    (
        "glob of a module alias",
        'use std::env as e;\nuse e::*;\nfn t() { var("DS_X"); }',
        {"var:DS_X": 1},
    ),
    (
        "glob beside self in one tree",
        'use std::env::{self, *};\nfn t() { var("DS_X"); }',
        {"var:DS_X": 1},
    ),
    (
        "use self:: chain",
        'use std::env::var as v2;\nuse self::v2 as v3;\nfn t() { v3("DS_X"); }',
        {"var:DS_X": 1},
    ),
    (
        "use crate:: chain",
        'use std::process::Command as C;\nuse crate::C as D;\nfn t() { D::new("g"); }',
        {"spawn": 1},
    ),
    (
        "a renamed compile-time macro",
        'use std::option_env as oe;\nconst A: Option<&str> = oe!("DS_X");',
        {"option_env!:DS_X": 1},
    ),
    (
        "a type alias in a module",
        'mod p { pub type C = std::process::Command; }\nfn t() { p::C::new("g"); }',
        {"spawn": 1},
    ),
    (
        "a re-export in a module",
        'mod p { pub use std::process::Command; }\nfn t() { p::Command::new("g"); }',
        {"spawn": 1},
    ),
    (
        "an associated type through Self",
        'use std::process::Command;\nstruct W;\nimpl W { type C = Command; fn f() { <Self::C>::new("g"); } }',
        {"spawn": 1},
    ),
    # -- macro metavariables: a read or a spawn whose path a macro fills in
    (
        "metavariable for the env function",
        'macro_rules! m { ($f:ident) => { std::env::$f("DS_X") }; }',
        {"var:DS_X": 1},
    ),
    (
        "metavariable for the env module",
        'macro_rules! m { ($m:ident) => { $m::var("DS_X") }; }',
        {"var:DS_X": 1},
    ),
    (
        "metavariable for the Command type, qualified",
        'macro_rules! m { ($c:ty) => { <$c>::new("g") }; }',
        {"spawn": 1},
    ),
    (
        "metavariable for the Command type, bare",
        'macro_rules! m { ($c:ident) => { $c::new("g") }; }',
        {"spawn": 1},
    ),
    (
        "a $crate path to Command",
        'use std::process::Command;\nmacro_rules! m { () => { $crate::Command::new("g") }; }',
        {"spawn": 1},
    ),
    # -- names that hide behind escapes
    ("escaped literal name, hex", 'std::env::var("\\x44S_X");', {"var:<non-literal>": 1}),
    ("escaped literal name, unicode", 'std::env::var("\\u{44}S_X");', {"var:<non-literal>": 1}),
    ("escaped compile-time name", 'const A: &str = env!("\\x44S_X");', {"env!:<non-literal>": 1}),
    # -- C functions that read the environment or start a process
    ("libc system", 'unsafe { libc::system(c"git".as_ptr()); }', {"libc:system": 1}),
    ("libc getenv", 'unsafe { libc::getenv(c"DS_X".as_ptr()); }', {"libc:getenv": 1}),
    ("libc setenv", "unsafe { libc::setenv(a, b, 1); }", {"libc:setenv": 1}),
    ("libc execvp", "unsafe { libc::execvp(a, b); }", {"libc:execvp": 1}),
    # -- Windows process creation (windows-sys is in Cargo.lock: ds-native and ds-spool use it)
    (
        "windows-sys CreateProcessW",
        "unsafe { windows_sys::Win32::System::Threading::CreateProcessW(a, b); }",
        {"winapi:CreateProcessW": 1},
    ),
    (
        "imported CreateProcessA",
        "use windows_sys::Win32::System::Threading::CreateProcessA;\nfn t() { unsafe { CreateProcessA(a); } }",
        {"winapi:CreateProcessA": 1},
    ),
    (
        "glob import of the threading module",
        "use windows_sys::Win32::System::Threading::*;\nfn t() { unsafe { CreateProcessAsUserW(a); } }",
        {"winapi:CreateProcessAsUserW": 1},
    ),
    (
        "the windows crate, ShellExecuteW",
        "unsafe { windows::Win32::UI::Shell::ShellExecuteW(a); }",
        {"winapi:ShellExecuteW": 1},
    ),
    ("WinExec", "unsafe { WinExec(cmd, 0); }", {"winapi:WinExec": 1}),
    (
        "a function the test declares itself",
        'extern "system" { fn CreateProcessW(a: u32); }\nfn t() { unsafe { CreateProcessW(1); } }',
        {"winapi:CreateProcessW": 2},  # the declaration is itself a finding, and so is the call
    ),
    # -- libc by glob and by raw syscall
    (
        "libc glob, bare system",
        'use libc::*;\nfn t() { unsafe { system(c"git".as_ptr()); } }',
        {"libc:system": 1},
    ),
    (
        "libc glob, bare getenv",
        'use libc::*;\nfn t() { unsafe { getenv(c"DS_X".as_ptr()); } }',
        {"libc:getenv": 1},
    ),
    (
        "libc syscall",
        "unsafe { libc::syscall(libc::SYS_execve, a, b, c); }",
        {"libc:syscall": 1},
    ),
]

CLEAN = [
    'let v = std::env::var("PATH");',
    'let v = std::env::var("SystemRoot").unwrap_or_default();',
    'let root = env!("CARGO_MANIFEST_DIR");',
    'let root = option_env!("CARGO_PKG_NAME");',
    'let c = hermetic::command("git");',
    "let c = ds_golden::hermetic::clean_command(exe);",
    'let v = ds_golden::hermetic::input("DS_PYTHON");',
    '// std::env::var("DS_PYTHON") is what this used to do',
    '/* Command::new("git") */',
    '/// ```\n/// let v = "std::env::var(\\"DS_X\\")";\n/// ```',
    'let script = r#"Command::new("git")"#;',
    'let s = "std::env::var(\\"DS_X\\")";',
    'let c = hermetic::command("git").env("GIT_DIR", "x");',
    "use std::process::Command;\nfn run(cmd: &mut Command) {}",
    'use clap::Command;\nfn t() { Command::new("ds"); }',
    'let v = os.environ.var("DS_X");',
    'let v = self.var("DS_X");',
    "let v: Vec<Command> = Vec::new();",
    "fn system(x: u8) {}\nfn t() { system(1); }",
    "let _ = libc::SYS_execve;",
    "use std::process::Command;\nmod m { pub fn f(c: &mut super::Command) {} }",
    'macro_rules! m { ($x:expr) => { $x.var("DS_X") }; }',
    'let name = "\\x44S_X";',
    'use clap::Command;\nmod m { pub fn f() { super::Command::new("ds"); } }',
]


ITEM_START = (
    "use ",
    "type ",
    "extern ",
    "const ",
    "macro_rules",
    "fn ",
    "#[",
    "mod ",
    "pub ",
    "struct ",
    "static ",
)


def as_unit(code: str) -> str:
    """``code`` as a Rust file: statements go into a function, items stay as they are."""
    return code if code.startswith(ITEM_START) else f"fn t() {{\n    {code}\n}}\n"


def test_the_guard_catches_imported_aliased_and_compile_time_spellings():
    wrong = []
    for what, code, expected in SPELLINGS:
        got = dict(findings(as_unit(code)))
        if got != expected:
            wrong.append(f"{what}: expected {expected}, got {got}")
    assert not wrong, "\n".join(wrong)


def test_the_scanner_does_not_flag_the_helper_comments_or_strings():
    wrong = []
    for code in CLEAN:
        got = dict(findings(as_unit(code)))
        if got:
            wrong.append(f"{code!r}: {got}")
    assert not wrong, "\n".join(wrong)


def test_a_direct_read_in_a_copy_of_a_real_test_fails_the_guard(tmp_path):
    """The mutation check: add one direct read to a real test and the guard must see it."""
    original = (RUST / "ds-doors/tests/reference_harness.rs").read_text(encoding="utf-8")
    assert not findings(original)
    mutated = original.replace(
        "#[test]\nfn repo_root_has_no_extended_length_prefix() {",
        '#[test]\nfn repo_root_has_no_extended_length_prefix() {\n    let _ = std::env::var("DS_PYTHON");',
    ).replace(
        "#[test]\r\nfn repo_root_has_no_extended_length_prefix() {",
        '#[test]\r\nfn repo_root_has_no_extended_length_prefix() {\r\n    let _ = std::env::var("DS_PYTHON");',
    )
    assert mutated != original
    assert dict(findings(mutated)) == {"var:DS_PYTHON": 1}


# ----------------------------------------------------------------------------- every unit


def write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / "rust" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


READ = 'fn t() { let _ = std::env::var("DS_X"); }\n'
SPAWN_IT = 'fn t() { let _ = std::process::Command::new("git"); }\n'


def test_the_guard_scans_every_unit_and_counts_sanctioned_reads(tmp_path):
    """Every compilation unit a test can be in is scanned, and a second sanctioned call fails."""
    manifest = '[package]\nname = "c"\nversion = "0.1.0"\n'
    write_tree(
        tmp_path,
        {
            "c/Cargo.toml": manifest
            + 'build = "src/custom_build.rs"\n[[test]]\nname = "odd"\npath = "src/odd.rs"\n'
            + '[dependencies]\nlib_x = { path = "../../outside/lib_x" }\n',
            # a build script the manifest places inside src/
            "c/src/custom_build.rs": READ,
            # a crate named by a path dependency, outside rust/, and one named by a workspace
            # `members` list; the tests of either are tests
            "d/Cargo.toml": manifest.replace('"c"', '"d"'),
            "d/build.rs": READ,
            "w/Cargo.toml": '[workspace]\nmembers = ["../../outside/member_y"]\n',
            # a test target the manifest places inside src/
            "c/src/odd.rs": READ,
            # a re-export hands the guarded std items to modules this scan cannot follow
            "c/tests/re.rs": "pub use std::env::var;\npub(crate) use std::process::Command as Cmd;\n",
            # a src file with no cfg(test) of its own, declared by `#[cfg(test)] mod checks;`
            "c/src/lib.rs": "pub fn f() {}\n#[cfg(test)]\nmod checks;\n",
            "c/src/checks.rs": READ,
            # a file called tests.rs is a test whoever declares it
            "c/src/sub/tests.rs": READ,
            # a `#[path]` module reached only from a cfg(test) declaration
            "c/src/a.rs": '#[cfg(test)]\n#[path = "helper_impl.rs"]\nmod helper;\n',
            "c/src/helper_impl.rs": SPAWN_IT,
            # an inline cfg(test) module, a `#[test]` fn outside one, `cfg(any(test, ..))`
            "c/src/b.rs": "pub fn f() {}\n#[cfg(test)]\nmod tests {\n" + READ + "}\n",
            "c/src/c.rs": "#[test]\n" + READ,
            "c/src/d.rs": '#[cfg(any(test, feature = "x"))]\n' + READ,
            # not test code: production reads stay out of the guard
            "c/src/prod.rs": READ + "#[cfg(not(test))]\n" + READ,
            # an inner attribute makes the whole file a test
            "c/src/e.rs": "#![cfg(test)]\n" + READ,
            "c/examples/ex.rs": READ,
            "c/benches/bench.rs": SPAWN_IT,
            "c/tests/it.rs": READ,
            # ds-golden is test support from top to bottom, whatever the file says
            "ds-golden/Cargo.toml": manifest.replace('"c"', '"ds-golden"'),
            "ds-golden/src/support.rs": READ,
            # a test-only attribute through cfg_attr, and a module path chosen through one
            "c/src/ca.rs": "#[cfg_attr(test, test)]\n" + READ,
            "c/src/attr.rs": '#[cfg(test)]\n#[cfg_attr(test, path = "attr_impl.rs")]\nmod x;\n',
            "c/src/attr_impl.rs": SPAWN_IT,
            "c/tests/common/mod.rs": SPAWN_IT,
            # a doctest is compiled and run by `cargo test`; an `ignore` one is not
            "c/src/doc.rs": '/// ```\n/// let _ = std::env::var("DS_X");\n/// ```\npub fn f() {}\n'
            '/// ```ignore\n/// let _ = std::env::var("DS_Y");\n/// ```\npub fn g() {}\n',
            # every way Markdown writes a code block, and the doctests rustdoc takes from them
            "c/src/fences.rs": '/// ````\n/// let _ = std::env::var("DS_A");\n/// ````\npub fn a() {}\n'
            '/// ````\n/// ```\n/// let _ = std::env::var("DS_I");\n/// ```\n/// ````\npub fn i() {}\n'
            '/// ~~~\n/// let _ = std::env::var("DS_B");\n/// ~~~\npub fn b() {}\n'
            '///   ```rust\n///   let _ = std::env::var("DS_C");\n///   ```\npub fn c() {}\n'
            '/// Example:\n///\n///     let _ = std::env::var("DS_D");\n///\npub fn d() {}\n'
            '#[doc = "```\\nlet _ = std::env::var(\\"DS_E\\");\\n```"]\npub fn e() {}\n'
            '/**\n```\nlet _ = std::env::var("DS_F");\n```\n*/\npub fn f() {}\n'
            '//! ```\n//! let _ = std::env::var("DS_G");\n//! ```\n'
            '/// ```text\n/// std::env::var("DS_H")\n/// ```\npub fn h() {}\n'
            '#[doc = "\\x60\\x60\\x60\\nlet _ = std::env::var(\\"DS_J\\");\\n\\x60\\x60\\x60"]\npub fn j() {}\n'
            '#[doc = "\\u{60}\\u{60}\\u{60}\\nlet _ = std::env::var(\\"DS_K\\");\\n\\u{60}\\u{60}\\u{60}"]\npub fn k() {}\n'
            '/// ```rust,no_run\n/// let _ = std::env::var("DS_L");\n/// ```\npub fn l() {}\n'
            '/// ```should_panic,edition2021\n/// let _ = std::env::var("DS_S");\n/// ```\npub fn m() {}\n',
            # doc text that is not one literal: concat!, include_str! by manifest path, cfg_attr
            "c/src/docs2.rs": '#![doc = include_str!(concat!(env!("CARGO_MANIFEST_DIR"), "/DOCS.md"))]\n',
            "c/DOCS.md": '```rust\nlet _ = std::env::var("DS_N");\n```\n',
            "c/src/docs3.rs": '#![cfg_attr(doc, doc = include_str!("../DOCS3.md"))]\n',
            "c/DOCS3.md": '```rust\nlet _ = std::env::var("DS_O");\n```\n',
            "c/src/docs4.rs": '#[doc = concat!("```", "\\nlet _ = std::env::var(\\"DS_P\\");\\n", "```")]\npub fn p() {}\n'
            '#![doc = include_str!(concat!(env!("OUT_DIR"), "/x.md"))]\n',
            # a crate README pulled in as the crate documentation is tested too
            "c/README.md": '# c\n\n```rust\nlet _ = std::env::var("DS_R");\n```\n',
            "../outside/lib_x/Cargo.toml": '[package]\nname = "lib_x"\nversion = "0.1.0"\n',
            "../outside/lib_x/tests/it.rs": READ,
            "../outside/member_y/Cargo.toml": '[package]\nname = "y"\nversion = "0.1.0"\n',
            "../outside/member_y/tests/it.rs": READ,
            "c/src/readme.rs": '#![doc = include_str!("../README.md")]\n',
            # an out-of-line module declared inside an inline cfg(test) module lives in its directory
            "c/src/host.rs": "#[cfg(test)]\nmod support {\n    mod inner;\n}\n",
            "c/src/host/support/inner.rs": READ,
            # include!() of a file outside any crate, by a path built from the manifest directory;
            # one that cannot be evaluated is a finding of its own, never silence
            "shared/x.rs": READ,
            "c/src/inc.rs": '#[cfg(test)]\nmod t {\n    include!(concat!(env!("CARGO_MANIFEST_DIR"), "/../shared/x.rs"));\n'
            '    include!(concat!(env!("OUT_DIR"), "/generated.rs"));\n}\n',
            # a crate below another crate is a crate: its tests are scanned, once
            "c/nested/n/Cargo.toml": '[package]\nname = "n"\nversion = "0.1.0"\n',
            "c/nested/n/tests/it.rs": READ,
            "c/nested/n/src/lib.rs": READ,  # production code of that crate: not a test
            # a production macro that reads the environment is a read at each test that invokes it
            "c/src/mac.rs": 'macro_rules! rd { () => { std::env::var("DS_M") }; }\n'
            "pub fn prod() { let _ = rd!(); }\n"
            "#[cfg(test)]\nmod t {\n    fn a() { rd!(); }\n    fn b() { rd!(); }\n}\n",
            # what production code re-exports under another name is the std item to a test
            "c/src/api.rs": "pub use std::process::Command as Cmd;\npub type Run = std::process::Command;\n"
            "pub mod e { pub use std::env::var as getenv; }\n",
            "c/tests/uses_api.rs": 'fn t() { c::api::Cmd::new("g"); c::api::Run::new("h"); '
            'let _ = c::api::e::getenv("DS_Z"); }\n',
        },
    )
    seen = scan(tmp_path)
    assert {k: dict(v) for k, v in seen.items()} == {
        "rust/c/src/checks.rs": {"var:DS_X": 1},
        "rust/c/src/sub/tests.rs": {"var:DS_X": 1},
        "rust/c/src/helper_impl.rs": {"spawn": 1},
        "rust/c/src/b.rs": {"var:DS_X": 1},
        "rust/c/src/c.rs": {"var:DS_X": 1},
        "rust/c/src/d.rs": {"var:DS_X": 1},
        "rust/c/src/e.rs": {"var:DS_X": 1},
        "rust/c/examples/ex.rs": {"var:DS_X": 1},
        "rust/c/benches/bench.rs": {"spawn": 1},
        "rust/c/src/custom_build.rs": {"var:DS_X": 1},
        "rust/d/build.rs": {"var:DS_X": 1},
        "rust/ds-golden/src/support.rs": {"var:DS_X": 1},
        "rust/c/src/ca.rs": {"var:DS_X": 1},
        "rust/c/src/attr_impl.rs": {"spawn": 1},
        "outside/lib_x/tests/it.rs": {"var:DS_X": 1},
        "outside/member_y/tests/it.rs": {"var:DS_X": 1},
        "rust/c/DOCS.md": {"var:DS_N": 1},
        "rust/c/DOCS3.md": {"var:DS_O": 1},
        "rust/c/src/docs4.rs": {"var:DS_P": 1, "doc:<unresolved>": 1},
        "rust/c/tests/it.rs": {"var:DS_X": 1},
        "rust/c/tests/common/mod.rs": {"spawn": 1},
        "rust/c/tests/re.rs": {"reexport": 2},
        "rust/c/src/odd.rs": {"var:DS_X": 1},
        "rust/c/src/doc.rs": {"var:DS_X": 1},
        "rust/c/src/fences.rs": {
            "var:DS_A": 1,
            "var:DS_B": 1,
            "var:DS_C": 1,
            "var:DS_D": 1,
            "var:DS_E": 1,
            "var:DS_F": 1,
            "var:DS_G": 1,
            "var:DS_I": 1,
            "var:DS_J": 1,
            "var:DS_K": 1,
            "var:DS_L": 1,
            "var:DS_S": 1,
        },
        "rust/c/README.md": {"var:DS_R": 1},
        "rust/c/src/host/support/inner.rs": {"var:DS_X": 1},
        "rust/shared/x.rs": {"var:DS_X": 1},
        "rust/c/src/inc.rs": {"include!:<unresolved>": 1},
        "rust/c/nested/n/tests/it.rs": {"var:DS_X": 1},
        "rust/c/src/mac.rs": {"var:DS_M": 2},
        "rust/c/tests/uses_api.rs": {"spawn": 2, "var:DS_Z": 1},
    }
    # The count is part of the sanction: a second call at the same file and key fails, and so
    # does an entry whose count no longer matches.
    key = ("rust/c/src/b.rs", "var:DS_X")
    sanctioned = {key: (1, "why")}
    assert not [v for v in violations(seen, sanctioned) if "b.rs" in v]
    twice = {rel: Counter(found) for rel, found in seen.items()}
    twice["rust/c/src/b.rs"]["var:DS_X"] += 1
    assert [v for v in violations(twice, sanctioned) if "b.rs" in v]
    assert stale(seen, {key: (2, "why")}) and not stale(seen, sanctioned)


def test_a_second_read_next_to_a_sanctioned_one_fails_the_guard():
    """The real file: add one more `var_os(<non-literal>)` to release_flow.rs and it is refused."""
    rel = "rust/ds-cli/tests/release_flow.rs"
    text = (ROOT / rel).read_text(encoding="utf-8")
    seen = scan()
    assert not violations(seen), "the tree is clean before the mutation"
    extra = "\nfn another_read(name: &str) { let _ = std::env::var_os(name); }\n"
    tokens, _ = tokenize(text + extra)
    mutated = scan_tokens(tokens, list(range(len(tokens))), read_imports(tokens))
    assert mutated["var_os:<non-literal>"] == 2
    assert violations({**seen, rel: mutated}) == [f"{rel}: var_os:<non-literal> x2 (sanctioned: 1)"]


def test_a_crate_that_starts_processes_by_itself_is_refused_until_it_is_listed(tmp_path):
    """assert_cmd, duct, xshell ... spawn without a `Command::new` this scan could read, so the
    scan refuses the dependency instead: in any dependency table, under any rename."""
    assert not spawn_crate_uses(), "no manifest in the tree depends on one"
    manifest = '[package]\nname = "c"\nversion = "0.1.0"\n'
    write_tree(
        tmp_path,
        {
            "c/Cargo.toml": manifest
            + '[dev-dependencies]\nassert_cmd = "2"\nfast = { package = "duct", version = "1" }\n'
            + "[target.'cfg(unix)'.build-dependencies]\nxshell = \"0.2\"\n"
            + '[dependencies]\nserde = "1"\n',
            "d/Cargo.toml": manifest.replace('"c"', '"d"') + '[dependencies]\nserde = "1"\n',
        },
    )
    assert spawn_crate_uses(tmp_path) == [
        "rust/c/Cargo.toml: assert_cmd",
        "rust/c/Cargo.toml: duct",
        "rust/c/Cargo.toml: xshell",
    ]


# What this scan does not see, written down. Each line is asserted unflagged, so closing a gap
# (or a new spelling starting to be caught) fails here and moves the line into SPELLINGS.
DECLARED_GAPS = [
    (
        "a production wrapper that reads the environment, called from a test: the read is the "
        "code under test's, and the helper scrubs the process it runs in",
        'fn t() { ds_x::getenv("DS_X"); }',
    ),
    (
        "a production function that hands back a Command already built",
        'fn t() { let c = ds_x::make_command("git"); }',
    ),
    (
        "a C function the test declares itself and calls without a libc path (a bare `getenv` may "
        "be the test's own)",
        'extern "C" { fn getenv(k: *const u8) -> *const u8; }\nfn t() { unsafe { getenv(b"DS_X\\0".as_ptr()); } }',
    ),
    (
        "a third-party spawn: refused as a dependency by name, not read as a call",
        'use assert_cmd::Command;\nfn t() { Command::cargo_bin("ds"); }',
    ),
    (
        "a function a macro takes as an argument and calls under another name",
        'macro_rules! call { ($f:path) => { $f("DS_X") }; }',
    ),
    (
        "an identifier assembled by a procedural macro",
        'fn t() { paste::paste! { std::env::[<v ar>]("DS_X") }; }',
    ),
]


def test_the_declared_gaps_are_still_gaps():
    closed = [what for what, code in DECLARED_GAPS if findings(as_unit(code))]
    assert not closed, "caught now, move to SPELLINGS and delete from DECLARED_GAPS:\n" + "\n".join(
        closed
    )
