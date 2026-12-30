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
_ATTRIBUTE = re.compile(r"\s*#\s*!?\s*\[")
_ATTRIBUTE_START = re.compile(r"#\s*(!?)\s*\[")
_CFG = re.compile(r"\s*cfg\s*\((.*)\)\s*\Z", re.S)
# The first word of the header of a ``{ .. }`` (after attributes and qualifiers) that makes its
# body a list of items or statements; any other first word (``struct``, ``enum``, ``match``,
# ``let``, ``return``, a name) makes it a comma-separated list of fields, variants, arms or
# struct-literal members.
_ITEM_HEADS = {"mod", "impl", "trait", "fn", "if", "while", "for", "loop", "else"}
_QUALIFIERS = {"pub", "unsafe", "async", "const", "extern", "default"}
_GROUP = re.compile(r"\([^()\[\]]*\)|\[[^()\[\]]*\]")
_ELSE = re.compile(r"else\b")
_MOD_DECL = re.compile(r"\s*(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*;")
_DECLARED_MOD = re.compile(r"\bmod\s+([A-Za-z_][A-Za-z0-9_]*)\s*;")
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


def _attribute_end(code: str, start: int) -> int:
    """The index after the ``]`` that closes the ``[`` at ``start``."""
    depth = 0
    for j in range(start, len(code)):
        if code[j] == "[":
            depth += 1
        elif code[j] == "]":
            depth -= 1
            if depth == 0:
                return j + 1
    return len(code)


def _cfg_value(text: str, i: int = 0) -> tuple[bool | None, int]:
    """The value of the cfg predicate at ``text[i:]`` when ``test`` is off and every other
    option is unknown: ``False`` (never compiled outside a test), ``True``, or ``None``."""
    m = re.compile(r"\s*([A-Za-z_][A-Za-z0-9_]*)").match(text, i)
    if not m:
        return None, len(text)
    name, i = m.group(1), m.end()
    if text[i : i + 1] == "(":
        values: list[bool | None] = []
        i += 1
        while i < len(text) and text[i] != ")":
            value, i = _cfg_value(text, i)
            values.append(value)
            while i < len(text) and text[i] in " \t\n\r,":
                i += 1
        i += 1
        if name == "not" and len(values) == 1:
            return (None if values[0] is None else not values[0]), i
        if name == "all":
            if False in values:
                return False, i
            return (True if all(v is True for v in values) else None), i
        if name == "any":
            if True in values:
                return True, i
            return (False if all(v is False for v in values) else None), i
        return None, i
    eq = re.compile(r"\s*=\s*r?\"\"").match(text, i)  # feature = ""
    if eq:
        return None, eq.end()
    return (False if name == "test" else None), i


def _test_only(attribute: str) -> bool:
    """Is ``attribute`` (the text between ``#[`` and ``]``) a ``cfg`` that is false unless the
    crate is built for its tests: ``cfg(test)``, ``cfg(all(test, ..))``, ``cfg(not(not(test)))``?
    ``cfg(not(test))`` and ``cfg(any(test, unix))`` are compiled in a normal build."""
    m = _CFG.match(attribute)
    return bool(m) and _cfg_value(m.group(1))[0] is False


def _header_start(code: str, brace: int) -> int:
    return max(code.rfind(c, 0, brace) for c in ";{}") + 1


def _lists_items(code: str, brace: int, parent: str = "") -> bool:
    """Does the ``{`` at ``brace`` open items or statements (a module, an impl, a function, a
    block) and not a comma-separated list (a struct, an enum, a match, a struct literal)? It is
    decided by the first word of the header, after attributes, qualifiers and what stands in
    brackets; a ``{`` inside ``(`` or ``[`` (``parent``) is always an expression. Calling a list
    of items a comma list ends an extent early, which is safe; the other way round is not."""
    if parent in ("(", "["):
        return False
    header = re.sub(r"'\w+\s*:", " ", code[_header_start(code, brace) : brace])  # a loop label
    while True:
        shorter = _GROUP.sub(" ", header)
        if shorter == header:
            break
        header = shorter
    words = [w for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", header) if w not in _QUALIFIERS]
    return not words or words[0] in _ITEM_HEADS


def _is_generic_open(code: str, i: int) -> bool:
    """Is the ``<`` at ``i`` the start of generic arguments, and not an operator (``<<``, ``<=``,
    ``<-``) or a comparison with a number (``1<2``)? ``a<b`` written without spaces is taken for
    generic arguments."""
    before, after = code[i - 1 : i], code[i + 1 : i + 2]
    if not before or not (before.isalnum() or before in "_:") or after in ("", " ", "=", "-", "<"):
        return False
    start = i
    while start and _IDENT_CHAR.match(code[start - 1]):
        start -= 1
    return not code[start : start + 1].isdigit()


def _extent_end(code: str, i: int, commas: bool) -> int:
    """The end of the item, field, variant, argument, arm or statement that starts at ``i``:
    after the next ``;`` or (in a list) ``,`` outside any brackets, after a ``{..}`` that is not
    continued (``else``, ``.``, ``?``), or at the delimiter that closes the enclosing one. A
    ``;`` or ``,`` right after the ``}`` is left behind, which is harmless to the scan."""
    n, depth, angle = len(code), 0, 0
    while i < n:
        c = code[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                return i
            depth -= 1
            if depth == 0 and c == "}":
                j = i + 1
                while j < n and code[j].isspace():
                    j += 1
                if _ELSE.match(code, j) or code[j : j + 1] in (".", "?"):
                    i = j
                    continue
                return i + 1
        elif depth == 0:
            if c == ";":
                return i + 1
            if c == "<" and _is_generic_open(code, i):
                angle += 1
            elif c == ">" and angle and code[i - 1 : i] not in ("-", "="):
                angle -= 1
            elif c == "," and commas and not angle:
                return i + 1
        i += 1
    return n


def drop_test_code(code: str) -> tuple[str, set[str]]:
    """``code`` without what ``#[cfg(test)]`` (or any ``cfg`` that is false outside a test) marks,
    and the names of the modules among them that live in a file of their own
    (``#[cfg(test)] mod tests;``).

    What an attribute marks depends on where it stands: an item, a statement, or inside a struct,
    enum, argument list, match or tuple, one field, variant, argument or arm up to its comma. An
    inner ``#![cfg(test)]`` marks the module or function it is in (the whole file at the top)."""
    external: set[str] = set()
    dropped: list[tuple[int, int]] = []
    stack: list[int] = []  # positions of the delimiters still open
    scanned = 0
    for m in _ATTRIBUTE_START.finditer(code):
        close = _attribute_end(code, m.end() - 1)
        if not _test_only(code[m.end() : close - 1]):
            continue
        for k in range(scanned, m.start()):
            if code[k] in "([{":
                stack.append(k)
            elif code[k] in ")]}" and stack:
                stack.pop()
        scanned = m.start()
        if m.group(1):  # #![cfg(test)]: the scope it stands in
            if not stack:
                return "", external
            if code[stack[-1]] == "{":
                dropped.append((_header_start(code, stack[-1]), _balanced_end(code, stack[-1])))
            continue
        enclosing = code[stack[-1]] if stack else ""
        parent = code[stack[-2]] if len(stack) > 1 else ""
        commas = enclosing in ("(", "[") or (
            enclosing == "{" and not _lists_items(code, stack[-1], parent)
        )
        i = close
        while True:  # further attributes on the same item
            a = _ATTRIBUTE.match(code, i)
            if not a:
                break
            i = _attribute_end(code, a.end() - 1)
        decl = _MOD_DECL.match(code, i)
        if decl:
            external.add(decl.group(1))
        dropped.append((m.start(), _extent_end(code, close, commas)))
    out: list[str] = []
    pos = 0
    for start, end in sorted(dropped):
        if start >= pos:
            out.append(code[pos:start])
        pos = max(pos, end)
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


# What a call into the C library or the Win32 API is, in the four terms of the policy. A libc name
# is an effect (a table below), a type or a constant (``libc::pid_t``, ``libc::EINTR``: ``_t``,
# ``c_*``, upper case, or one of ``_LIBC_TYPES``), or harmless (``_LIBC_PURE``); any other name is
# refused until it is classified, so a function the tables do not know cannot pass as a type.
_LIBC = {
    "process": (
        "fork vfork execv execve execvp execvpe execl execle execlp fexecve kill killpg waitpid "
        "wait waitid wait3 wait4 setsid setpgid setpgrp setuid setgid setrlimit prlimit posix_spawn "
        "posix_spawnp system clone prctl ptrace exit _exit abort dlopen dlsym dlclose unshare "
        "setns seteuid setegid setreuid setregid setresuid setresgid capset signal sigaction raise "
        "pthread_create"
    ),
    "net": (
        "socket socketpair connect bind listen accept accept4 send sendto sendmsg recv recvfrom "
        "recvmsg shutdown getsockopt setsockopt getsockname getpeername getaddrinfo "
        "gethostbyname getnameinfo sendfile getifaddrs"
    ),
    "fs": (
        "open open64 openat creat unlink unlinkat rename renameat mkdir mkdirat rmdir chmod fchmod "
        "chown fchown lchown stat lstat fstat stat64 symlink symlinkat link linkat readlink "
        "readlinkat truncate ftruncate opendir readdir closedir access faccessat fopen mkfifo "
        "mknod realpath chdir fchdir chroot mount umount statfs statvfs utimes utimensat flock "
        "read write readv writev pread pwrite close dup dup2 dup3 pipe pipe2 mmap munmap mprotect "
        "msync fcntl ioctl lseek fsync fdatasync getdents getdents64 freopen fdopen fread fwrite "
        "fclose tmpfile mkstemp mkdtemp getcwd fstatat statx lstat64 fstat64 rewinddir seekdir "
        "telldir umask"
    ),
}
_LIBC_CAPABILITY = {name: cap for cap, names in _LIBC.items() for name in names.split()}
# ``syscall`` is every one of them: the number it is given says which.
_LIBC_ANY = ("syscall",)
_LIBC_PURE = set(
    "getpid getppid getuid geteuid getgid getegid gettid sysconf getpagesize isatty getrlimit "
    "getrusage".split()
)
_LIBC_TYPES = set(
    "rlimit rusage timeval timespec tm iovec pollfd sigaction sigset winsize termios sockaddr "
    "sockaddr_in sockaddr_in6 sockaddr_un sockaddr_storage in_addr in6_addr".split()
)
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
_REDIRECT = re.compile(r"#\s*!?\s*\[[^\]]*\bpath\s*=")
_MACRO_CALL = re.compile(
    r"((?:[A-Za-z_][A-Za-z0-9_]*\s*::\s*)*[A-Za-z_][A-Za-z0-9_]*)\s*!\s*([(\[{])"
)
_INCLUDE_ARG = re.compile(r'\s*r?"(\d+)"\s*,?\s*[)\]}]')
# A path that starts with one of these is not a name a ``use`` introduced.
_EXTERNAL = ("std", "core", "alloc", *FFI_CRATES)
_ROOTS = (*_EXTERNAL, "crate", "self", "super")


def _macro_is(candidates: set[tuple[str, ...]], name: str) -> bool:
    """Is a macro that may be any of ``candidates`` the standard library's ``name!``?"""
    return any(c[-1] == name and (len(c) == 1 or c[0] in ("std", "core")) for c in candidates)


def _macro_calls(code: str):
    """Each macro call in ``code`` with every full path its name may stand for, through ``use``
    renames and globs (``use core::include as inc; inc!(..)``): ``(match, candidates)``."""
    names, globs = _scope(code)
    prefixes = _glob_prefixes(globs, names)
    for m in _MACRO_CALL.finditer(code):
        path = tuple(_IDENT.findall(m.group(1)))
        yield m, _candidates(path, names, prefixes)


def redirects(code: str) -> bool:
    """Does ``code`` take module source from somewhere the file list does not show
    (``#[path = "..."]``, also under ``cfg_attr``, and ``include!``, also renamed with ``use``)?
    The scan cannot follow it, so a kernel file may not."""
    return bool(_REDIRECT.search(code)) or any(
        _macro_is(c, "include") for _, c in _macro_calls(code)
    )


def include_problems(text: str, file: Path, crate_dir: Path) -> list[str]:
    """What is wrong with the ``include_str!`` and ``include_bytes!`` in the source ``text`` of
    ``file`` (also renamed with ``use``): their path must be a string literal that names a file
    inside the crate (the path is relative to the file that has the macro). They embed a file the
    scan does not read, so the file has to be one the crate owns."""
    out: list[str] = []
    strings: list[str] = []
    code = strip_literals(text, strings)
    for m, candidates in _macro_calls(code):
        name = next((n for n in ("include_str", "include_bytes") if _macro_is(candidates, n)), "")
        if not name:
            continue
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
        names.setdefault(alias or path[-1], set()).add(path)
    for crate, alias in _EXTERN_CRATE_AS.findall(code):
        names.setdefault(alias or crate, set()).add((crate,))
    return names, globs


def _by_name(
    path: tuple[str, ...],
    names: dict[str, set[tuple[str, ...]]],
    used: frozenset[str] = frozenset(),
) -> set[tuple[str, ...]]:
    """``path`` and what it stands for when its first segment is a name a ``use`` introduced
    (``l::fork`` after ``use libc as l``), followed through any number of further renames. A name
    is followed once on a chain, so ``use a as b; use b as a;`` ends."""
    out = {path}
    if path[0] not in used:
        for target in names.get(path[0], ()):
            out |= _by_name(target + path[1:], names, used | {path[0]})
    return out


def _glob_prefixes(globs, names) -> set[tuple[str, ...]]:
    prefixes: set[tuple[str, ...]] = set()
    for g in globs:
        prefixes |= _by_name(g, names)
    return prefixes


def _candidates(path, names, prefixes) -> set[tuple[str, ...]]:
    """Every full path ``path`` may stand for: through renames, after a glob import, and when a
    segment after the first is a name a ``use`` introduced (``crate::l::kill`` and ``ffi::l::kill``
    after ``use libc as l``, in this file or in a module of the crate). The file is read as one
    scope, so a local module that has the name of an imported one is reported as the import."""
    out: set[tuple[str, ...]] = set()
    work: list[tuple[tuple[str, ...], frozenset[str]]] = [(path, frozenset())]
    while work:
        start, used = work.pop()
        for q in _by_name(start, names):
            if q in out:
                continue
            out.add(q)
            if q[0] not in _ROOTS:
                out |= {g + q for g in prefixes}
            for i, seg in enumerate(q[1:], 1):
                if seg in names and seg not in used:
                    work += [(t + q[i + 1 :], used | {seg}) for t in names[seg]]
    return out


def _resolved(code: str) -> tuple[set[tuple[str, ...]], set[tuple[str, ...]]]:
    """Every path ``code`` names, each in every full form it may stand for (through ``use``
    renames and glob imports), and the glob prefixes."""
    names, globs = _scope(code)
    prefixes = _glob_prefixes(globs, names)
    paths = use_paths(code) + [
        tuple(_IDENT.findall(m.group(0))) for m in _INLINE_PATH.finditer(code)
    ]
    out: set[tuple[str, ...]] = set()
    for path in paths:
        out |= _candidates(path, names, prefixes)
    return out, prefixes


def _libc_known(name: str) -> bool:
    return (
        name in _LIBC_CAPABILITY
        or name in _LIBC_ANY
        or name in _LIBC_PURE
        or name in _LIBC_TYPES
        or name[0].isupper()
        or name.endswith("_t")
        or name.startswith("c_")
    )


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
    for p in sorted(p for p in paths if p[0] == "libc" and len(p) > 1 and p[1] != "*"):
        if not _libc_known(p[1]):
            out.append(
                f"names {'::'.join(p)}, which is neither a libc function the scan classifies nor "
                f"a type or a constant; classify it in core/gates/rust_source_scan.py first"
            )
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


def declared_modules(code: str) -> set[str]:
    """The names of the ``mod name;`` declarations in ``code`` (already without test code)."""
    return set(_DECLARED_MOD.findall(code))


def module_files(path: Path, names: set[str]) -> set[Path]:
    """The files of the modules ``names`` (``mod <name>;``) declared in ``path``."""
    here = path.parent if path.name in ("lib.rs", "main.rs", "mod.rs") else path.parent / path.stem
    return {f for n in names for f in (here / f"{n}.rs", here / n / "mod.rs")}
