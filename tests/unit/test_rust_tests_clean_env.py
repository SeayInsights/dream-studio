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
``let f = std::env::var``. Each (file, call) pair in ``SANCTIONED`` below is deliberate and names
how many times it may occur, so a second read next to a sanctioned one fails. An entry nothing
matches any more, or that matches a different number of times, fails too.

Why a tokenizer and not a Rust parser. The tree-sitter grammar ``ds-native`` carries is Rust-side:
reaching it from this test means building ``ds-native`` (a C toolchain and minutes) on every run of
the Python unit suite, which has no cargo and must give the same answer on every machine, and a
helper binary would need a third-party crate admitted to ``canonical/policies/kernel-dependencies.yaml``
for a check that is not product code. The question asked here is narrow (which paths name
``std::env::*`` or ``std::process::Command``), and Rust answers it with name resolution over ``use``
declarations, ``type`` aliases and paths, all of which a lexer plus a small resolver reads exactly.
What the lexer does not read, it over-approximates (every ``use`` in a file applies to the whole
file; a ``cfg`` it cannot decide is treated as on), so a miss costs a false alarm, never a bypass.
"""

from __future__ import annotations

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

Token = tuple[str, str]  # (kind, text): id, str, chr, life, num, p

_IDENT = re.compile(r"(?:r#)?[^\W\d]\w*")
_NUM = re.compile(r"\d[\w]*(?:\.\d\w*)?")
_RAW_STR = re.compile(r'(?:b|c)?r(#*)"')
_STR = re.compile(r'(?:b|c)?"')


def tokenize(text: str) -> tuple[list[Token], list[str]]:
    """Rust ``text`` as tokens, and the doc-comment runs it holds (for the doctests in them).

    Comments produce no token. A string or char literal is one token whose text is its content,
    raw strings included, so code inside a string is data and never scanned as code.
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


# ----------------------------------------------------------------------------- name resolution


class Imports:
    """What a file's ``use`` declarations, ``type`` aliases and ``extern crate``s name."""

    def __init__(self) -> None:
        self.aliases: dict[str, list[tuple[str, ...]]] = {}
        self.globs: list[tuple[str, ...]] = []
        self.public: list[tuple[str, ...]] = []  # `pub use` leaves and globs
        self.use_spans: list[tuple[int, int]] = []

    def add(self, alias: str, path: tuple[str, ...]) -> None:
        if alias != "_" and path:
            self.aliases.setdefault(alias, []).append(path)

    def expand(self, segs: tuple[str, ...], depth: int = 0) -> list[tuple[str, ...]]:
        """Every full path ``segs`` can name once its first segment is looked up as an alias."""
        if depth < 8 and segs and segs[0] in self.aliases:
            out: list[tuple[str, ...]] = []
            for target in self.aliases[segs[0]]:
                if target == segs[:1]:
                    continue
                out.extend(full + segs[1:] for full in self.expand(target, depth + 1))
            return out or [segs]
        return [segs]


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
        imp.add(alias, path)
        if pub:
            imp.public.append(path)
        return i
    return i


def read_imports(tokens: list[Token]) -> Imports:
    imp = Imports()
    for i, (kind, text) in enumerate(tokens):
        if kind != "id":
            continue
        if text == "use" and not (i and tokens[i - 1] == ("p", ".")):
            pub = is_id(tokens, i - 1, "pub") or (
                is_p(tokens, i - 1, ")") and any(is_id(tokens, k, "pub") for k in range(i - 5, i))
            )
            end = parse_use_tree(tokens, i + 1, (), imp, pub)
            imp.use_spans.append((i, end))
        elif text == "extern" and is_id(tokens, i + 1, "crate") and is_id(tokens, i + 3, "as"):
            imp.add(tokens[i + 4][1] if i + 4 < len(tokens) else "", (tokens[i + 2][1],))
        elif text == "type" and tokens[i - 1 : i] != [("p", ".")]:
            j = i + 2 if is_id(tokens, i + 1) else i
            if is_p(tokens, j, "<"):
                j = close_angle(tokens, j) + 1
            if is_p(tokens, j, "=") and j > i:
                segs, _ = read_path(tokens, j + 1)
                imp.add(tokens[i + 1][1], tuple(segs))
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
    """The string literal that is the whole first argument of the call opening at ``open_at``."""
    if (
        is_p(tokens, open_at, "(")
        and open_at + 2 < len(tokens)
        and tokens[open_at + 1][0] == "str"
        and tokens[open_at + 2][0] == "p"
        and tokens[open_at + 2][1] in (",", ")")
    ):
        return tokens[open_at + 1][1]
    return None


def in_families(name: str) -> bool:
    return name.upper().startswith(FAMILIES)


def classify(path: tuple[str, ...], imp: Imports) -> str | None:
    """What a resolved path names: ``env:<fn>``, ``spawn`` or ``None``."""
    if len(path) >= 2 and path[-2] == "env" and path[-1] in ENV_FNS | ENV_LISTS:
        return f"env:{path[-1]}"
    if (
        len(path) == 1
        and path[0] in ENV_FNS | ENV_LISTS
        and any(g and g[-1] == "env" for g in imp.globs)
    ):
        return f"env:{path[0]}"
    if path[-2:] == ("Command", "new") and (len(path) == 2 or path[-3] == "process"):
        return "spawn"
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


def scan_tokens(tokens: list[Token], indices: list[int], imp: Imports) -> Counter[str]:
    """The findings in the tokens at ``indices`` (resolved against ``imp``)."""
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
        # A macro: `env!("X")`, `std::env!(..)`.
        if is_p(tokens, j, "!") and segs[-1] in COMPILE_TIME_MACROS and j + 1 < len(tokens):
            if tokens[j + 1][1] in OPENERS and tokens[j + 1][0] == "p":
                name = literal_arg(tokens, j + 1)
                if name is None:
                    found[f"{segs[-1]}!:<non-literal>"] += 1
                elif in_families(name):
                    found[f"{segs[-1]}!:{name}"] += 1
            continue
        for full in imp.expand(tuple(prefix) + tuple(segs)):
            what = classify(full, imp)
            if what is None:
                continue
            if what == "spawn":
                found["spawn"] += 1
            else:
                call = what.split(":", 1)[1]
                if call in ENV_LISTS:
                    found["vars:*"] += 1
                else:
                    name = literal_arg(tokens, j)
                    if name is None:
                        found[f"{call}:<non-literal>"] += 1
                    elif in_families(name):
                        found[f"{call}:{name}"] += 1
            break
    return found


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
    path = [t for k, t in attr if k == "id"]
    return len(attr) == 2 * len(path) - 1 and path[-1] in ("test", "bench")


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


def out_of_line_files(tokens: list[Token], indices: list[int], path: Path) -> list[Path]:
    """Files a scanned unit pulls in: ``mod x;``, ``#[path = ".."] mod x;``, ``include!("..")``."""
    wanted = set(indices)
    root_like = path.name in ("lib.rs", "main.rs", "mod.rs", "build.rs") or path.parent.name in (
        "tests",
        "examples",
        "benches",
    )
    base = path.parent if root_like else path.parent / path.stem
    out: list[Path] = []
    pending: str | None = None
    for i in sorted(wanted):
        kind, text = tokens[i]
        if (kind, text) == ("p", "#") and is_p(tokens, i + 1, "["):
            attr = tokens[i + 2 : close_of(tokens, i + 1)]
            if len(attr) >= 3 and attr[0] == ("id", "path") and attr[2][0] == "str":
                pending = attr[2][1]
        elif kind == "p" and text in (";", "{", "}"):
            pending = None
        elif (kind, text) == ("id", "mod") and is_id(tokens, i + 1) and is_p(tokens, i + 2, ";"):
            name = tokens[i + 1][1]
            if pending is not None:
                out.append(path.parent / pending)
            else:
                out.extend([base / f"{name}.rs", base / name / "mod.rs"])
            pending = None
        elif (kind, text) == ("id", "include") and is_p(tokens, i + 1, "!"):
            lit = literal_arg(tokens, i + 2)
            if lit is not None:
                out.append(path.parent / lit)
    return [p.resolve() for p in out if p.is_file()]


FENCE = re.compile(r"^```([^\n]*)\n(.*?)^```", re.M | re.S)
RUN_AS_TEST = re.compile(r"(?:rust|should_panic|no_run|compile_fail|edition\d+|test_harness)")


def doctests(docs: list[str]) -> list[str]:
    """The code blocks in doc comments that ``cargo test`` compiles as doctests."""
    blocks: list[str] = []
    for doc in docs:
        for m in FENCE.finditer(doc + "\n"):
            info = [w for w in re.split(r"[,\s]+", m.group(1).strip()) if w]
            if all(RUN_AS_TEST.fullmatch(w) for w in info):
                lines = (re.sub(r"^#( |$)", "", ln) for ln in m.group(2).split("\n"))
                blocks.append("\n".join(lines))
    return blocks


def cargo_targets(crate: Path) -> list[Path]:
    """Source files a crate's manifest names for tests, benches, examples and the build script."""
    manifest = tomllib.loads((crate / "Cargo.toml").read_text(encoding="utf-8"))
    paths = [t["path"] for kind in ("test", "bench", "example") for t in manifest.get(kind, [])]
    build = manifest.get("package", {}).get("build")
    if isinstance(build, str):
        paths.append(build)
    return [(crate / p).resolve() for p in paths if (crate / p).is_file()]


def crates(root: Path) -> list[Path]:
    return sorted(p.parent for p in (root / "rust").glob("*/Cargo.toml"))


def scan_unit(path: Path, whole: bool, src: bool) -> tuple[Counter[str], list[Path]]:
    """Findings in one file, and the files it pulls in. ``whole``: every token is test code."""
    tokens, docs = tokenize(path.read_text(encoding="utf-8"))
    imp = read_imports(tokens)
    regions = None if whole else cfg_test_regions(tokens)
    indices = indices_of(regions, len(tokens))
    found = scan_tokens(tokens, indices, imp)
    if regions is None:
        found["reexport"] += reexports(imp)
    if src:
        for block in doctests(docs):
            snippet, _ = tokenize(block)
            found.update(scan_tokens(snippet, list(range(len(snippet))), read_imports(snippet)))
    return +found, out_of_line_files(tokens, indices, path)


def scan(root: Path = ROOT) -> dict[str, Counter[str]]:
    """Findings per file, as ``{relative path: {key: count}}``, over every compilation unit."""
    seen: dict[str, Counter[str]] = {}
    whole_files: set[Path] = set()
    partial_files: set[Path] = set()
    src_files: set[Path] = set()
    for crate in crates(root):
        support = crate.name in TEST_SUPPORT_CRATES
        for path in sorted(crate.rglob("*.rs")):
            parts = path.relative_to(crate).parts
            if parts[0] == "target":
                continue
            if parts[0] == "src":
                src_files.add(path.resolve())
                if support or path.name == "tests.rs" or "tests" in parts[1:-1]:
                    whole_files.add(path.resolve())
                else:
                    partial_files.add(path.resolve())
            else:
                whole_files.add(path.resolve())
        whole_files.update(cargo_targets(crate))
    results: dict[Path, Counter[str]] = {}
    scanned_whole: dict[Path, bool] = {}
    queue = sorted(whole_files | partial_files)
    while queue:
        path = queue.pop(0)
        whole = path in whole_files
        if path in scanned_whole and (scanned_whole[path] or not whole):
            continue
        found, pulled = scan_unit(path, whole, path in src_files)
        results[path] = found
        scanned_whole[path] = whole
        for extra in pulled:
            if extra not in whole_files:
                whole_files.add(extra)
                queue.append(extra)
    for path, found in results.items():
        rel = path.relative_to(root.resolve()).as_posix()
        if rel != HELPER and found:
            seen[rel] = found
    return seen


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
    tokens, _ = tokenize(text)
    return scan_tokens(tokens, list(range(len(tokens))), read_imports(tokens))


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
]


ITEM_START = ("use ", "type ", "extern ", "const ", "macro_rules", "fn ", "#[")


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
            + 'build = "build.rs"\n[[test]]\nname = "odd"\npath = "src/odd.rs"\n',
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
            "c/build.rs": READ,
            "c/tests/it.rs": READ,
            "c/tests/common/mod.rs": SPAWN_IT,
            # a doctest is compiled and run by `cargo test`; an `ignore` one is not
            "c/src/doc.rs": '/// ```\n/// let _ = std::env::var("DS_X");\n/// ```\npub fn f() {}\n'
            '/// ```ignore\n/// let _ = std::env::var("DS_Y");\n/// ```\npub fn g() {}\n',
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
        "rust/c/build.rs": {"var:DS_X": 1},
        "rust/c/tests/it.rs": {"var:DS_X": 1},
        "rust/c/tests/common/mod.rs": {"spawn": 1},
        "rust/c/tests/re.rs": {"reexport": 2},
        "rust/c/src/odd.rs": {"var:DS_X": 1},
        "rust/c/src/doc.rs": {"var:DS_X": 1},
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
