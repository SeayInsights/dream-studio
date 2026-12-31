"""Is a hook command one Dream Studio wrote? Decided by its exact shape, never by a substring.

Releases of Dream Studio registered hooks in a user's Claude Code ``settings.json`` that the
product no longer ships. ``ds doctor`` finds and retires them, and it must not touch a user's own
hook whose command merely *mentions* one of those names (``echo 'see -m emitters.claude_code.run'``,
``python -m emitters.claude_code.runner``, ``python /srv/myemitters/claude_code/run.py``,
``python ~/myproject/hooks/run.py``).

A command is split at its unquoted shell control operators (``; | & < > &&`` and the rest, a
newline, a backtick, ``$(``) and is Studio's only when EVERY segment is. A segment is Studio's
only when it is a Python interpreter, its flags, and then one of

* ``-m <module>`` where the module is exactly one of ``modules``;
* a script whose path ends, component by component, in one of ``scripts`` (paths that only Dream
  Studio's own tree has), and only the FIRST argument that is not a flag is the script;
* a script that is one of ``hooks_dir_files`` under ``<claude_dir>/hooks/`` (a name every tool's
  hook directory might hold, so the place and the file decide: see below);
* ``-c <code>`` where the code is exactly ``one_liner`` with one of ``one_liner_paths`` (the
  filesystem-walking one-liner the first installer wrote), not text that merely contains it.

A ``hooks_dir_files`` script is Studio's when it is ``<claude_dir>/hooks/<name>`` and either the
file no longer exists (the historical name is enough) or it carries the signature of the copy the
old installer made (its first 4 KiB hold the signature, or start with the retired-stub marker). A
file that exists there with no signature is the user's own and is kept. Anywhere else the same
name counts only for an absolute path to a file that exists and carries the signature (another
config root's copy). ``~`` is not expanded and a relative path is never read.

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
from collections.abc import Callable
from pathlib import Path

_TARGETS = json.loads(Path(__file__).with_name("studio_hook_targets.json").read_text("utf-8"))

# A Python interpreter's file name: python, python3, python3.12, python3.13t (free-threaded),
# pythonw, py, with or without .exe.
_INTERPRETER = re.compile(r"(python([0-9]+(\.[0-9]+)*t?)?w?|py)(\.exe)?")
# Flags that take the next word as their value (``-I -X utf8 -m ...`` is what the installer wrote).
_FLAGS_WITH_A_VALUE = ("-W", "-X", "--check-hash-based-pycs")
_SPACE = " \t\r\x0b\x0c"
_OPERATORS = ";|&<>\n`"
_FOLD = {ord(c): ord(c) + 32 for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
_HEAD_BYTES = 4096


def _segments(command: str) -> list[list[str]]:
    """The commands of *command*, each as its shell words.

    Single and double quotes group (and hide an operator); a backslash is just a character, since
    it is a path separator here; an unclosed quote runs to the end. An operator outside quotes
    ends the segment, and so do a backtick and ``$(``, which begin another command.
    """
    segments: list[list[str]] = [[]]
    word: list[str] = []
    started = False
    quote = ""
    i = 0
    while i < len(command):
        ch = command[i]
        i += 1
        if quote:
            if ch == quote:
                quote = ""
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
        elif ch in "\"'":
            quote = ch
            started = True
        else:
            word.append(ch)
            started = True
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
    return path.startswith(("/", "\\")) or re.match(r"[A-Za-z]:", path) is not None


def _is_interpreter(program: str) -> bool:
    parts = _components(program)
    return bool(parts) and _INTERPRETER.fullmatch(_fold(parts[-1])) is not None


def read_head(path: str) -> str | None:
    """The first 4 KiB of the file at *path* as text, or None when it cannot be read."""
    try:
        with open(path, "rb") as handle:
            return handle.read(_HEAD_BYTES).decode("utf-8", "replace")
    except OSError:
        return None


def _carries_signature(head: str, signature: str) -> bool:
    return head.startswith(_TARGETS["retired_stub_marker"]) or signature in head


def _is_studio_script(
    path: str,
    windows: bool,
    claude_dir: str | None,
    head_of: Callable[[str], str | None],
) -> bool:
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
        if claude_dir is not None:
            root = _components(claude_dir)
            if fold:
                root = [_fold(part) for part in root]
            if have[: len(have) - len(want)] == root:
                head = head_of(path)
                return head is None or _carries_signature(head, signature)
        if _absolute(path):
            head = head_of(path)
            if head is not None and _carries_signature(head, signature):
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


def _is_studio_segment(
    words: list[str],
    windows: bool,
    claude_dir: str | None,
    head_of: Callable[[str], str | None],
) -> bool:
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
    head_of: Callable[[str], str | None] | None = None,
) -> bool:
    """True when *command* is a Dream Studio hook by exact shape; anything not text is not.

    *claude_dir* is the config root whose ``settings.json`` holds the command: without it a
    script under ``hooks/`` is never Studio's. *head_of* reads a file's head (``read_head``).
    """
    if not isinstance(command, str):
        return False
    if windows is None:
        windows = os.name == "nt"
    root = None if claude_dir is None else str(claude_dir)
    segments = _segments(command)
    return bool(segments) and all(
        _is_studio_segment(s, windows, root, head_of or read_head) for s in segments
    )
