"""A syntactic reading of Rust source, for the kernel dependency policy.

``core.gates.kernel_dependencies`` holds some kernel modules to the crates they name and to the
operating-system capabilities they use. Both are questions about what a source file says, so they
need the file with its comments and the text of its string literals taken out, and with its
``use`` declarations expanded. A line-by-line regular expression got three of those wrong: a ``//``
inside a string hid the rest of the line, ``use {sha2};`` and ``extern crate sha2;`` named a crate
without the ``name::`` or ``use name`` shapes the pattern knew, and a block comment was read as code.

This is a lexer and a ``use`` expander, not a Rust parser. It does not see an effect that has no
spelling in the file (a macro that expands to ``std::fs``), and it reads a local module or enum
variant named like a dependency (``crate::libc::x()``) as the dependency, so what it proves is
*necessary*, not sufficient: the policy says so under ``not_covered``.
"""

from __future__ import annotations

import posixpath
import re
from pathlib import Path

CAPABILITIES = ("fs", "net", "process", "unsafe")

_IDENT_CHAR = re.compile(r"[A-Za-z0-9_]")
_CFG_TEST = re.compile(r"#\s*\[\s*cfg\s*\(\s*test\s*\)\s*\]")
_ATTRIBUTE = re.compile(r"\s*#\s*!?\s*\[")
_MOD_DECL = re.compile(r"\s*(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*;")
_USE = re.compile(r"\buse\s+([^;]*);")
_EXTERN_CRATE = re.compile(r"\bextern\s+crate\s+([A-Za-z_][A-Za-z0-9_]*)")
_USE_TOKEN = re.compile(r"::|[{},*]|[A-Za-z_][A-Za-z0-9_]*")


def strip_literals(text: str, strings: list[str] | None = None) -> str:
    """``text`` without comments (line and nested block) and with each string or character
    literal reduced to empty quotes, so what is left is code and only code. Newlines are kept.
    A raw identifier (``r#fs``) is written as the identifier it names (``fs``).

    With a list for ``strings``, the text of each string literal is appended to it and the
    literal is written as its position in the list (``"3"``): the code stays code and only code,
    and the text can still be looked up where a macro takes it as an argument."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        two = text[i : i + 2]
        if two == "//":
            while i < n and text[i] != "\n":
                i += 1
        elif two == "/*":
            depth, i = 1, i + 2
            while i < n and depth:
                if text[i : i + 2] == "/*":
                    depth, i = depth + 1, i + 2
                elif text[i : i + 2] == "*/":
                    depth, i = depth - 1, i + 2
                else:
                    if text[i] == "\n":
                        out.append("\n")
                    i += 1
        elif c == "r" and _raw_string_start(text, i):
            hashes = 0
            j = i + 1
            while text[j] == "#":
                hashes, j = hashes + 1, j + 1
            end = text.find('"' + "#" * hashes, j + 1)
            end = n if end < 0 else end + 1 + hashes
            out.append(_literal(strings, text[j + 1 : max(j + 1, end - 1 - hashes)], "r"))
            out.extend("\n" for ch in text[i:end] if ch == "\n")
            i = end
        elif c == "r" and text[i + 1 : i + 2] == "#" and _raw_ident_start(text, i):
            i += 2  # r#fs is the identifier fs
        elif c == '"':
            i += 1
            start = i
            while i < n and text[i] != '"':
                if text[i] == "\\":
                    i += 1
                if i < n and text[i] == "\n":
                    out.append("\n")
                i += 1
            out.append(_literal(strings, text[start:i]))
            i += 1
        elif c == "'":
            j = _char_literal_end(text, i)
            if j:
                out.append("''")
                i = j
            else:
                out.append(c)  # a lifetime: 'a, 'static
                i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _literal(strings: list[str] | None, body: str, prefix: str = "") -> str:
    if strings is None:
        return prefix + '""'
    strings.append(body)
    return f'{prefix}"{len(strings) - 1}"'


def _raw_ident_start(text: str, i: int) -> bool:
    """``r#name`` at ``i`` (a raw identifier), not the tail of an identifier."""
    if i and _IDENT_CHAR.match(text[i - 1]):
        return False
    return bool(re.match(r"[A-Za-z_]", text[i + 2 : i + 3]))


def _raw_string_start(text: str, i: int) -> bool:
    """``r"``, ``r#"`` or ``br"``... at ``i``, not the tail of an identifier such as ``bar"``."""
    if i and _IDENT_CHAR.match(text[i - 1]) and text[i - 1] not in "bc":
        return False
    if i > 1 and text[i - 1] in "bc" and _IDENT_CHAR.match(text[i - 2]):
        return False
    j = i + 1
    while j < len(text) and text[j] == "#":
        j += 1
    return j < len(text) and text[j] == '"'


def _char_literal_end(text: str, i: int) -> int:
    """The index after the character literal that opens at ``i``, or 0 when it is a lifetime."""
    if text[i + 1 : i + 2] == "\\":
        j = text.find("'", i + 3)
        return j + 1 if j > 0 else 0
    if text[i + 2 : i + 3] == "'" and text[i + 1 : i + 2] not in ("", "'"):
        return i + 3
    return 0


def _balanced_end(code: str, start: int) -> int:
    """The index after the ``}`` that closes the ``{`` at ``start``."""
    depth = 0
    for j in range(start, len(code)):
        if code[j] == "{":
            depth += 1
        elif code[j] == "}":
            depth -= 1
            if depth == 0:
                return j + 1
    return len(code)


def drop_test_code(code: str) -> tuple[str, set[str]]:
    """``code`` without the items marked ``#[cfg(test)]``, and the names of the modules among
    them that live in a file of their own (``#[cfg(test)] mod tests;``)."""
    out: list[str] = []
    external: set[str] = set()
    pos = 0
    for m in _CFG_TEST.finditer(code):
        if m.start() < pos:
            continue
        out.append(code[pos : m.start()])
        i = m.end()
        while True:  # further attributes on the same item
            a = _ATTRIBUTE.match(code, i)
            if not a:
                break
            close = code.find("]", a.end())
            i = len(code) if close < 0 else close + 1
        decl = _MOD_DECL.match(code, i)
        if decl:
            external.add(decl.group(1))
            pos = decl.end()
            continue
        brace, semi = code.find("{", i), code.find(";", i)
        if brace >= 0 and (semi < 0 or brace < semi):
            pos = _balanced_end(code, brace)
        else:
            pos = len(code) if semi < 0 else semi + 1
    out.append(code[pos:])
    return "".join(out), external


def use_paths(code: str) -> list[tuple[str, ...]]:
    """Every path a ``use`` declaration in ``code`` names, groups expanded: ``use a::{b, c::d};``
    gives ``(a, b)`` and ``(a, c, d)``. A glob ends in ``*``. ``self`` in a group is its prefix."""
    return [path for path, _ in use_declarations(code)]


def use_declarations(code: str) -> list[tuple[tuple[str, ...], str | None]]:
    """Every ``use`` path as in ``use_paths``, with the name it is renamed to (``use a::b as c``,
    ``use a::{self as c}``), or ``None`` when it is not renamed."""
    found: list[tuple[tuple[str, ...], str | None]] = []
    for m in _USE.finditer(code):
        tokens = _USE_TOKEN.findall(m.group(1))
        try:
            sub, _ = _parse_use(tokens, 0, ())
        except IndexError:
            continue  # not a use tree this reader understands; nothing to report from it
        found.extend(sub)
    return found


def _parse_use(tokens: list[str], i: int, prefix: tuple[str, ...]):
    segments = prefix
    if tokens[i] == "::":
        i += 1
    while True:
        t = tokens[i]
        if t == "{":
            i += 1
            found: list[tuple[tuple[str, ...], str | None]] = []
            while tokens[i] != "}":
                sub, i = _parse_use(tokens, i, segments)
                found.extend(sub)
                if tokens[i] == ",":
                    i += 1
            return found, i + 1
        if t == "*":
            return [(segments + ("*",), None)], i + 1
        i += 1
        if t != "self" or not segments:
            segments = segments + (t,)
        alias = None
        if i < len(tokens) and tokens[i] == "as":
            alias = tokens[i + 1]
            i += 2
        if i < len(tokens) and tokens[i] == "::":
            i += 1
            continue
        return [(segments, alias)], i


def crate_names_used(code: str, candidates: set[str]) -> set[str]:
    """Which of the crates in ``candidates`` (package names) ``code`` names: as the root of a
    ``use`` path (grouped or not), in ``extern crate``, or in a path anywhere (``name::item``)."""
    roots = {p[0] for p in use_paths(code)}
    roots |= set(_EXTERN_CRATE.findall(code))
    used = set()
    for dep in candidates:
        ident = dep.replace("-", "_")
        if ident in roots or re.search(rf"\b{ident}\s*::", code):
            used.add(dep)
    return used


# What a call into the C library or the Win32 API is, in the four terms of the policy. A name that
# is in no table (``libc::pid_t``, ``libc::EINTR``) is a type or a constant, not an effect.
_LIBC = {
    "process": (
        "fork vfork execv execve execvp execvpe execl execle execlp fexecve kill killpg waitpid "
        "wait waitid wait3 wait4 setsid setpgid setpgrp setuid setgid setrlimit prlimit posix_spawn "
        "posix_spawnp system clone prctl ptrace exit _exit abort"
    ),
    "net": (
        "socket socketpair connect bind listen accept accept4 send sendto sendmsg recv recvfrom "
        "recvmsg shutdown getsockopt setsockopt getsockname getpeername getaddrinfo "
        "gethostbyname getnameinfo"
    ),
    "fs": (
        "open open64 openat creat unlink unlinkat rename renameat mkdir mkdirat rmdir chmod fchmod "
        "chown fchown lchown stat lstat fstat stat64 symlink symlinkat link linkat readlink "
        "readlinkat truncate ftruncate opendir readdir closedir access faccessat fopen mkfifo "
        "mknod realpath chdir fchdir chroot mount umount statfs statvfs utimes utimensat flock"
    ),
}
_LIBC_CAPABILITY = {name: cap for cap, names in _LIBC.items() for name in names.split()}
# ``syscall`` is every one of them: the number it is given says which.
_LIBC_ANY = ("syscall",)
# The parts of ``windows_sys`` a kernel file may name, and what each is for (``None``: nothing in
# the four terms). A path outside this list is a refusal, not a guess: ``windows_sys`` is every
# Win32 API there is, and a table of the dangerous ones would be missing the next one.
_WINDOWS_ALLOWED: dict[tuple[str, ...], str | None] = {
    ("Win32", "Foundation"): None,
    ("Win32", "System", "Threading"): "process",
    ("Win32", "System", "JobObjects"): "process",
    ("Win32", "System", "Diagnostics", "ToolHelp"): "process",
    ("Win32", "Storage", "FileSystem"): "fs",
    ("Win32", "Networking", "WinSock"): "net",
}
FFI_CRATES = ("libc", "windows_sys")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_INLINE_PATH = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*(?:\s*::\s*[A-Za-z_][A-Za-z0-9_]*)+"
)
_EXTERN_CRATE_AS = re.compile(
    r"\bextern\s+crate\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s+as\s+([A-Za-z_][A-Za-z0-9_]*))?"
)
_EXTERN_BLOCK = re.compile(r'\bextern\s*(?:""\s*)?\{')
_ASM = re.compile(r"\b(?:global_asm|naked_asm|asm)\s*!")
_ASM_NAMES = ("asm", "global_asm", "naked_asm")
# ``#[path = ".."]``, ``#[cfg_attr(unix, path = "..")]`` and ``include!``: module source from a
# place the file list does not show.
_REDIRECT = re.compile(r"#\s*!?\s*\[[^\]]*\bpath\s*=|\binclude\s*!")
_INCLUDE_DATA = re.compile(r"\binclude_(?:str|bytes)\s*!\s*([(\[{])")
_INCLUDE_ARG = re.compile(r'\s*r?"(\d+)"\s*,?\s*[)\]}]')
# A path that starts with one of these is not a name a ``use`` introduced.
_ROOTS = ("std", "core", "alloc", "crate", "self", "super", *FFI_CRATES)


def redirects(code: str) -> bool:
    """Does ``code`` take module source from somewhere the file list does not show
    (``#[path = "..."]``, also under ``cfg_attr``, and ``include!``)? The scan cannot follow it,
    so a kernel file may not."""
    return bool(_REDIRECT.search(code))


def include_problems(text: str, file: Path, crate_dir: Path) -> list[str]:
    """What is wrong with the ``include_str!`` and ``include_bytes!`` in the source ``text`` of
    ``file``: their path must be a string literal that names a file inside the crate (the path
    is relative to the file that has the macro). They embed a file the scan does not read, so the
    file has to be one the crate owns."""
    out: list[str] = []
    strings: list[str] = []
    code = strip_literals(text, strings)
    for m in _INCLUDE_DATA.finditer(code):
        name = m.group(0).split("!")[0].strip()
        arg = _INCLUDE_ARG.match(code, m.end())
        if not arg:
            out.append(f"{name}! with a path that is not a plain string literal")
            continue
        given = strings[int(arg.group(1))]
        raw = given.replace("\\", "/")
        if raw.startswith("/") or re.match(r"[A-Za-z]:", raw):
            out.append(f'{name}!("{given}") with an absolute path')
            continue
        here = file.parent.relative_to(crate_dir).as_posix()
        target = posixpath.normpath(posixpath.join(here, raw))
        if target == ".." or target.startswith("../"):
            out.append(f'{name}!("{given}") reaches outside the crate')
    return out


def _scope(code: str) -> tuple[dict[str, set[tuple[str, ...]]], set[tuple[str, ...]]]:
    """The names a file's ``use`` declarations and ``extern crate`` items introduce, each with the
    full path it stands for, and the prefixes of its glob imports."""
    names: dict[str, set[tuple[str, ...]]] = {}
    globs: set[tuple[str, ...]] = set()
    for path, alias in use_declarations(code):
        if path[-1] == "*":
            globs.add(path[:-1])
            continue
        name = alias or path[-1]
        if name != "_":
            names.setdefault(name, set()).add(path)
    for crate, alias in _EXTERN_CRATE_AS.findall(code):
        if crate != "self":
            names.setdefault(alias or crate, set()).add((crate,))
    return names, globs


def _by_name(path: tuple[str, ...], names: dict[str, set[tuple[str, ...]]]) -> set[tuple[str, ...]]:
    """``path`` and what it stands for when its first segment is a name a ``use`` introduced
    (``l::fork`` after ``use libc as l``), followed through further renames."""
    out = {path}
    frontier = [path]
    for _ in range(4):
        step = []
        for p in frontier:
            for target in names.get(p[0], ()):
                q = target + p[1:]
                if q not in out:
                    out.add(q)
                    step.append(q)
        frontier = step
    return out


def _resolved(code: str) -> tuple[set[tuple[str, ...]], set[tuple[str, ...]]]:
    """Every path ``code`` names, each in every full form it may stand for (through ``use``
    renames and glob imports), and the glob prefixes."""
    names, globs = _scope(code)
    prefixes: set[tuple[str, ...]] = set()
    for g in globs:
        prefixes |= _by_name(g, names)
    paths = use_paths(code) + [
        tuple(_IDENT.findall(m.group(0))) for m in _INLINE_PATH.finditer(code)
    ]
    out: set[tuple[str, ...]] = set()
    for path in paths:
        for q in _by_name(path, names):
            out.add(q)
            if q[0] not in _ROOTS:
                out |= {g + q for g in prefixes}
    return out, prefixes


def _windows_allowed(rest: tuple[str, ...]) -> bool:
    return any(rest[: len(a)] == a or a[: len(rest)] == rest for a in _WINDOWS_ALLOWED)


def ffi_problems(code: str) -> list[str]:
    """What in ``code`` reaches the operating system in a way the capability scan cannot read: a
    glob import of ``libc`` or ``windows_sys``, an ``extern`` block, inline assembly, and a
    ``windows_sys`` path outside the few the policy reads. One phrase each, for a sentence that
    begins with the file."""
    paths, prefixes = _resolved(code)
    out: list[str] = []
    for root in sorted({g[0] for g in prefixes if g[0] in FFI_CRATES}):
        out.append(
            f"imports {root} with a glob, so what it calls cannot be read from the file; "
            f"name the items"
        )
    if _EXTERN_BLOCK.search(code):
        out.append("has an `extern` block, which declares foreign functions the scan cannot name")
    if _ASM.search(code) or any(
        p[0] in ("std", "core") and p[1:2] == ("arch",) and p[-1] in _ASM_NAMES for p in paths
    ):
        out.append("uses inline assembly, which can make any system call")
    allowed = ", ".join("::".join(a) for a in _WINDOWS_ALLOWED)
    for p in sorted(p for p in paths if p[0] == "windows_sys" and p[-1] != "*"):
        if not _windows_allowed(p[1:]):
            out.append(
                f"names {'::'.join(p)}, which is not one of the windows_sys modules the policy "
                f"reads ({allowed})"
            )
    return out


def _capabilities_of(path: tuple[str, ...]) -> set[str]:
    root, rest = path[0], path[1:]
    if root == "std" and rest:
        if rest[0] in ("fs", "net", "process"):
            return {rest[0]}
        if rest[0] == "os" and len(rest) > 2 and rest[2] in ("fs", "net", "process"):
            return {rest[2]}
    elif root == "libc" and rest:
        if rest[0] in _LIBC_ANY:
            return {"fs", "net", "process"}
        if rest[0] in _LIBC_CAPABILITY:
            return {_LIBC_CAPABILITY[rest[0]]}
    elif root == "windows_sys":
        return {
            cap for prefix, cap in _WINDOWS_ALLOWED.items() if cap and rest[: len(prefix)] == prefix
        }
    return set()


def capabilities_used(code: str) -> set[str]:
    """Which of ``fs``, ``net``, ``process`` and ``unsafe`` ``code`` uses.

    The first three are the ``std`` modules of that name (also under ``std::os::<platform>``) and
    the calls into ``libc`` and ``windows_sys`` that do the same thing at the system level, however
    the file spells the path: through ``use`` renames (``use libc as l``, ``use std::os::unix
    as u``, ``extern crate libc as l``), a module imported on its way (``use std::os;
    os::unix::fs``) or a glob (``use std::*``, ``use std::os::*``)."""
    used: set[str] = set()
    paths, _ = _resolved(code)
    for path in paths:
        used |= _capabilities_of(path)
    if re.search(r"\bunsafe\b", code):
        used.add("unsafe")
    return used


def source_files(crate_dir: Path) -> list[Path]:
    return sorted((crate_dir / "src").rglob("*.rs"))


def read_code(path: Path) -> tuple[str, set[str]]:
    """The code of one file with literals and test items removed, and its external test modules."""
    return drop_test_code(strip_literals(path.read_text(encoding="utf-8")))


def external_test_files(path: Path, names: set[str]) -> set[Path]:
    """The files of ``#[cfg(test)] mod <name>;`` declared in ``path``."""
    here = path.parent if path.name in ("lib.rs", "main.rs", "mod.rs") else path.parent / path.stem
    return {f for n in names for f in (here / f"{n}.rs", here / n / "mod.rs")}
