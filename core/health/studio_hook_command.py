"""Is a hook command one Dream Studio wrote? Decided by its exact shape, never by a substring.

Releases of Dream Studio registered hooks in a user's Claude Code ``settings.json`` that the
product no longer ships. ``ds doctor`` finds and retires them, and it must not touch a user's own
hook whose command merely *mentions* one of those names (``echo 'see -m emitters.claude_code.run'``,
``python -m emitters.claude_code.runner``, ``python /srv/myemitters/claude_code/run.py``,
``python ~/myproject/hooks/run.py``).

A command is split at its unquoted shell control operators (``; | & < > &&`` and the rest, a
newline, a bare carriage return, a backtick, ``$(``) and is Studio's only when EVERY segment is. A
``#`` that begins a word starts a comment that runs to the newline and opens no quote. Quoting the
shell could read differently from this split (a backslash before a quote, a quote never closed,
``$(`` or a backtick inside double quotes) makes the command unprovable, and a command that is not
provably Studio's is kept. The split reads the quoting of bash, dash and PowerShell, where both
quote kinds group. ``cmd.exe`` is not read: under it a single quote does not group, so
``python -m runtime.dispatch.hooks Stop 'a & b'`` runs ``b'`` there, which this split does not
see. That is a known limit of this reading, not something it guards against. A segment is
Studio's only when it is a Python interpreter, its flags, and then one of

* ``-m <module>`` where the module is exactly one of ``modules``;
* a script whose path ends, component by component, in one of ``scripts`` (paths that only Dream
  Studio's own tree has), and only the FIRST argument that is not a flag is the script. A user's
  own copy of such a tree (``/srv/x/runtime/dispatch/hooks.py``) ends the same way and is taken
  for Studio's; the substring markers this replaced did the same;
* a script that is one of ``hooks_dir_files`` under ``<claude_dir>/hooks/`` (a name every tool's
  hook directory might hold, so the place and the file decide: see below);
* ``-c <code>`` where the code is exactly ``one_liner`` with one of ``one_liner_paths`` (the
  filesystem-walking one-liner the first installer wrote), not text that merely contains it.

or, with no interpreter, one of the compiled hooks of the old installer: a program whose path ends
in one of ``native_commands`` (``.exe`` allowed) with no argument or one event name.

A ``hooks_dir_files`` script is Studio's when it is ``<claude_dir>/hooks/<name>`` (both absolute)
and either the file no longer exists (the historical name is enough) or it is the old
installer's copy: the retired stub (the marker is the first text of the file), or a module whose
first statement, after an optional BOM and ``#!`` line, is the docstring whose first line is the
historical one (all 17 and 18 historical revisions of the two scripts have it). A file that
exists there with some other content is the user's own and is kept, and so is one that exists
and cannot be read (denied, locked, a directory, a dangling link, a pipe): only a missing name is
"gone", and only a regular file is ever opened, so reading cannot block. Anywhere else the same
name counts only for an absolute path to a file that exists and is the old copy (another config
root's copy; the substring markers this replaced retired such a command without looking, so a
copy that is gone, or that is not the old one, is now kept). ``~`` is not expanded and a relative
path, or a relative *claude_dir*, is never read; a drive-relative path (``C:foo\\hooks\\run.py``,
which depends on the working directory of drive C) is relative.

A script or program path that no file can have (it ends in ``/``, ``\\`` or ``.``, as in
``.../hooks/run.py/`` or ``.../ds-enqueue/``) is never Studio's: the system answers "not a
directory" for it when the file is there, which would read as gone. And "gone" is believed only
for a path spelled for this host: a backslash or a drive letter on a host that is not Windows is
not a name the system resolves, so a script spelled that way under the config root is kept, not
retired as gone (the by-name ``scripts`` and the old copy that exists and is signed are unchanged).

What is kept, on purpose: a mixed chain (``<studio> && <user>``) is kept whole and not rewritten,
because splitting a shell command is not something the doctor can do safely. The cost is a dead
Studio hook left behind, which prints an error on each event, and which is minor next to deleting
a hook the user wrote.

The table is ``studio_hook_targets.json``, which ``rust/ds-install/src/studio_hook.rs`` embeds and
reads the same way; ``tests/unit/health/test_studio_hook_targets_agree.py`` holds the two
implementations to one answer. Keep the algorithm here and there in step.

Case is ignored when the host is Windows, and for a path spelled as a Windows path (a backslash
or a drive letter), wherever it is read. Only ASCII letters fold, so the answer never depends on
how a language lowercases the rest of Unicode.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable
from pathlib import Path

_TARGETS = json.loads(Path(__file__).with_name("studio_hook_targets.json").read_text("utf-8"))

# A Python interpreter's file name: python, python3, python3.12, python3.13t (free-threaded),
# pythonw, py, with or without .exe.
_INTERPRETER = re.compile(r"(python([0-9]+(\.[0-9]+)*t?)?w?|py)(\.exe)?")
# Flags that take the next word as their value (``-I -X utf8 -m ...`` is what the installer wrote).
_FLAGS_WITH_A_VALUE = ("-W", "-X", "--check-hash-based-pycs")
_SPACE = " \t\x0b\x0c"
# A bare carriage return ends a command in PowerShell and is only whitespace to bash; it is read as
# an end here, so the commands on both sides must each be Studio's.
_OPERATORS = ";|&<>\n\r`"
_FOLD = {ord(c): ord(c) + 32 for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
_HEAD_BYTES = 4096


class _Unreadable:
    """A file that exists but cannot be shown to be Studio's: keep the hook that runs it."""

    def __repr__(self) -> str:
        return "UNREADABLE"


UNREADABLE = _Unreadable()
Head = str | None | _Unreadable  # the file's head; None: the file is gone; UNREADABLE: it is not


def _segments(command: str) -> list[list[str]] | None:
    """The commands of *command*, each as its shell words, or None when it cannot be split safely.

    Single and double quotes group (and hide an operator); a backslash is just a character, since
    it is a path separator here. An operator outside quotes ends the segment, and so do a
    backtick and ``$(``, which begin another command. A ``#`` that begins a word starts a comment,
    which runs to the next newline and opens no quote (``# don't`` is a comment, not the start of
    a string that could swallow the lines after it); the comment's own operators still end the
    segment, which only ever keeps more. Whatever the shell could read differently from this
    reading is not split at all: a backslash before a quote (an escaped quote), a quote that is
    never closed, and ``$(`` or a backtick inside double quotes (the shell runs them there) make
    the command unprovable, and a command that is not provably Studio's is kept.
    """
    segments: list[list[str]] = [[]]
    word: list[str] = []
    started = False
    comment = False
    quote = ""
    i = 0
    while i < len(command):
        ch = command[i]
        i += 1
        if ch == "\\" and command[i : i + 1] in ("'", '"'):
            return None
        if quote:
            if ch == quote:
                quote = ""
            elif quote == '"' and (ch == "`" or (ch == "$" and command[i : i + 1] == "(")):
                return None
            else:
                word.append(ch)
            continue
        operator = ch in _OPERATORS or (ch == "$" and command[i : i + 1] == "(")
        if operator or ch in _SPACE:
            if started:
                segments[-1].append("".join(word))
                word, started = [], False
            if operator:
                segments.append([])
                if ch == "$":
                    i += 1
                comment = comment and ch != "\n"
        elif comment:
            word.append(ch)
            started = True
        elif ch in "\"'":
            quote = ch
            started = True
        else:
            comment = ch == "#" and not started
            word.append(ch)
            started = True
    if quote:
        return None
    if started:
        segments[-1].append("".join(word))
    return [s for s in segments if s]


def _fold(text: str) -> str:
    return text.translate(_FOLD)


def _components(path: str) -> list[str]:
    return [part for part in re.split(r"[\\/]", path) if part not in ("", ".")]


def _windows_spelled(path: str) -> bool:
    return "\\" in path or re.match(r"[A-Za-z]:", path) is not None


def _absolute(path: str) -> bool:
    """A rooted path. ``C:foo`` is not: it is relative to the working directory of drive C."""
    return path.startswith(("/", "\\")) or re.match(r"[A-Za-z]:[\\/]", path) is not None


def _names_a_file(path: str) -> bool:
    """False for a path no file can have: it ends in a separator or in ``.``.

    ``hooks/run.py/`` is a directory's spelling and the system answers "not a directory" for it
    when ``run.py`` is a file, which reads as "gone"; the file may be there, so it is not provable.
    """
    return re.split(r"[\\/]", path)[-1] not in ("", ".")


def _is_interpreter(program: str) -> bool:
    parts = _components(program)
    return bool(parts) and _INTERPRETER.fullmatch(_fold(parts[-1])) is not None


def read_head(path: str) -> Head:
    """The first 4 KiB of the file at *path* as text; None when it is gone; UNREADABLE otherwise.

    Only a missing name (or a missing directory on the way) is "gone". A file that is there and
    cannot be read (denied, locked, a directory, a dangling link, a pipe, a device) is a file the
    doctor cannot show to be Studio's, so it is UNREADABLE and nothing is opened that could
    block: only a regular file is ever opened.
    """
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        return UNREADABLE
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return UNREADABLE
        with open(path, "rb") as handle:
            return handle.read(_HEAD_BYTES).decode("utf-8", "replace")
    except (OSError, ValueError):
        return UNREADABLE


def _carries_signature(head: str, signature: str) -> bool:
    """Whether *head* is the start of a copy the old installer made.

    Either the retired stub (its marker is the very first text of the file), or the old script
    itself: an optional BOM, an optional ``#!`` line, and then a module docstring whose first
    line is exactly the historical one. Text that only quotes the signature (a comment, a later
    string, a docstring that starts differently) is the user's.
    """
    if head.startswith(_TARGETS["retired_stub_marker"]):
        return True
    text = head.removeprefix("\ufeff")
    if text.startswith("#!"):
        newline = text.find("\n")
        if newline < 0:
            return False
        text = text[newline + 1 :]
    lead = '"""' + signature + "."
    if not text.startswith(lead):
        return False
    rest = text[len(lead) :]
    return rest.startswith(("\n", "\r", '"""'))


def _is_studio_script(
    path: str,
    windows: bool,
    claude_dir: str | None,
    head_of: Callable[[str], Head],
) -> bool:
    if not _names_a_file(path):
        return False
    fold = windows or _windows_spelled(path)
    have = _components(path)
    if fold:
        have = [_fold(part) for part in have]
    for target in _TARGETS["scripts"]:
        want = target.split("/")
        if len(have) >= len(want) and have[len(have) - len(want) :] == want:
            return True
    for name, signature in _TARGETS["hooks_dir_files"].items():
        want = ["hooks", *name.split("/")]
        if len(have) < len(want) or have[len(have) - len(want) :] != want:
            continue
        if claude_dir is not None and _absolute(claude_dir) and _absolute(path):
            root = _components(claude_dir)
            if fold:
                root = [_fold(part) for part in root]
            if have[: len(have) - len(want)] == root:
                head = head_of(path)
                if head is None:
                    # Gone only where the host can look: a path spelled for another host
                    # (backslashes, a drive letter) is not a name this system resolves.
                    return windows or not _windows_spelled(path)
                return isinstance(head, str) and _carries_signature(head, signature)
        if _absolute(path):
            head = head_of(path)
            if isinstance(head, str) and _carries_signature(head, signature):
                return True
    return False


def _is_studio_module(module: str, windows: bool) -> bool:
    return (_fold(module) if windows else module) in _TARGETS["modules"]


def _is_ident(ch: str) -> bool:
    return ch == "_" or ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9")


def _is_studio_one_liner(code: str) -> bool:
    """Whether *code* is the table's ``one_liner`` and nothing else, with one of its paths."""
    pos = 0
    var: str | None = None
    path: str | None = None
    for piece in re.split(r"(\{v\}|\{path\}|\{args\})", _TARGETS["one_liner"]):
        if piece == "{v}":
            if var is None:
                end = pos
                while end < len(code) and _is_ident(code[end]):
                    end += 1
                if end == pos or code[pos].isdigit():
                    return False
                var = code[pos:end]
            piece = var
        elif piece == "{path}":
            if path is None:
                found = [p for p in _TARGETS["one_liner_paths"] if code.startswith(p, pos)]
                if not found:
                    return False
                path = found[0]
            piece = path
        elif piece == "{args}":
            if code.startswith(",'", pos):
                end = pos + 2
                while end < len(code) and code[end].isascii() and code[end].isalpha():
                    end += 1
                if end == pos + 2 or code[end : end + 1] != "'":
                    return False
                piece = code[pos : end + 1]
            else:
                piece = ""
        if not code.startswith(piece, pos):
            return False
        pos += len(piece)
    return pos == len(code)


def _is_native_command(words: list[str], windows: bool) -> bool:
    """The compiled hooks the old installer registered, by exact trailing path and arguments.

    ``"<repo>/runtime/hooks/enqueue-native/target/release/ds-enqueue.exe" PostToolUse``: the
    program's path ends, component by component, in one of ``native_commands`` (``.exe`` allowed
    on the last), and it takes no argument or one event name. Their sources were deleted, so the
    command only fails; a ``ds-enqueue`` anywhere else is somebody else's.
    """
    if len(words) > 2 or (len(words) == 2 and words[1] not in _TARGETS["native_events"]):
        return False
    if not _names_a_file(words[0]):
        return False
    fold = windows or _windows_spelled(words[0])
    have = _components(words[0])
    if fold:
        have = [_fold(part) for part in have]
    if have and have[-1].endswith(".exe"):
        have[-1] = have[-1][: -len(".exe")]
    return any(
        len(have) >= len(want) and have[len(have) - len(want) :] == want
        for want in (target.split("/") for target in _TARGETS["native_commands"])
    )


def _is_studio_segment(
    words: list[str],
    windows: bool,
    claude_dir: str | None,
    head_of: Callable[[str], Head],
) -> bool:
    if _is_native_command(words, windows):
        return True
    if not _is_interpreter(words[0]):
        return False
    rest = words[1:]
    i = 0
    while i < len(rest):
        word = rest[i]
        if word == "-m" or word == "-c":
            if i + 1 >= len(rest):
                return False
            value = rest[i + 1]
        elif word.startswith(("-m", "-c")):
            value = word[2:]
            word = word[:2]
        elif word in _FLAGS_WITH_A_VALUE:
            i += 2
            continue
        elif word.startswith("-") and word != "-":
            i += 1
            continue
        else:
            return _is_studio_script(word, windows, claude_dir, head_of)
        return _is_studio_module(value, windows) if word == "-m" else _is_studio_one_liner(value)
    return False


def is_studio_hook_command(
    command: object,
    windows: bool | None = None,
    claude_dir: str | Path | None = None,
    head_of: Callable[[str], Head] | None = None,
) -> bool:
    """True when *command* is a Dream Studio hook by exact shape; anything not text is not.

    *claude_dir* is the config root whose ``settings.json`` holds the command: without it, or
    when it is not an absolute path, a script under ``hooks/`` is Studio's only as an absolute path
    to an existing file that is the old installer's copy (another config root's, or a signed copy
    anywhere); the name alone is enough only under *claude_dir* itself. *head_of* reads a file's
    head (``read_head``).
    """
    if not isinstance(command, str):
        return False
    if windows is None:
        windows = os.name == "nt"
    root = None if claude_dir is None else str(claude_dir)
    segments = _segments(command)
    return (
        segments is not None
        and bool(segments)
        and all(_is_studio_segment(s, windows, root, head_of or read_head) for s in segments)
    )
