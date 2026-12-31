"""Is a hook command one Dream Studio wrote? Decided by its exact shape, never by a substring.

Releases of Dream Studio registered hooks in a user's Claude Code ``settings.json`` that the
product no longer ships. ``ds doctor`` finds and retires them, and it must not touch a user's own
hook whose command merely *mentions* one of those names (``echo 'see -m emitters.claude_code.run'``,
``python -m emitters.claude_code.runner``, ``python /srv/myemitters/claude_code/run.py``).

A command is Studio's only when it is a Python interpreter followed by its flags and then one of

* ``-m <module>`` where the module is exactly one of ``modules``;
* a script whose path ends, component by component, in one of ``scripts``;
* ``-c <code>`` where the code calls ``one_liner_call`` on one of ``one_liner_paths`` (the
  filesystem-walking one-liner the first installer wrote).

The three lists are in ``studio_hook_targets.json``, which ``rust/ds-install/src/studio_hook.rs``
embeds and reads the same way; ``tests/unit/health/test_studio_hook_targets_agree.py`` holds the
two implementations to one answer. Keep the algorithm here and there in step.

Case is ignored when the host is Windows, and for a path spelled as a Windows path (a backslash
or a drive letter), wherever it is read. Only ASCII letters fold, so the answer never depends on
how a language lowercases the rest of Unicode.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

_TARGETS = json.loads(Path(__file__).with_name("studio_hook_targets.json").read_text("utf-8"))

# A Python interpreter's file name: python, python3, python3.12, pythonw, py, with or without .exe.
_INTERPRETER = re.compile(r"(python([0-9]+(\.[0-9]+)*)?w?|py)(\.exe)?")
# Flags that take the next word as their value (``-I -X utf8 -m ...`` is what the installer wrote).
_FLAGS_WITH_A_VALUE = ("-W", "-X", "--check-hash-based-pycs")
_SPACE = " \t\n\r\x0b\x0c"
_FOLD = {ord(c): ord(c) + 32 for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}


def _words(command: str) -> list[str]:
    """The shell words of *command*: single and double quotes group, a backslash is just a
    character (it is a path separator here), and an unclosed quote runs to the end."""
    words: list[str] = []
    word: list[str] = []
    started = False
    quote = ""
    for ch in command:
        if quote:
            if ch == quote:
                quote = ""
            else:
                word.append(ch)
        elif ch in "\"'":
            quote = ch
            started = True
        elif ch in _SPACE:
            if started:
                words.append("".join(word))
                word, started = [], False
        else:
            word.append(ch)
            started = True
    if started:
        words.append("".join(word))
    return words


def _fold(text: str) -> str:
    return text.translate(_FOLD)


def _components(path: str) -> list[str]:
    return [part for part in re.split(r"[\\/]", path) if part not in ("", ".")]


def _windows_spelled(path: str) -> bool:
    return "\\" in path or re.match(r"[A-Za-z]:", path) is not None


def _is_interpreter(program: str) -> bool:
    parts = _components(program)
    return bool(parts) and _INTERPRETER.fullmatch(_fold(parts[-1])) is not None


def _is_studio_script(path: str, windows: bool) -> bool:
    fold = windows or _windows_spelled(path)
    have = _components(path)
    if fold:
        have = [_fold(part) for part in have]
    for target in _TARGETS["scripts"]:
        want = target.split("/")
        if len(have) >= len(want) and have[len(have) - len(want) :] == want:
            return True
    return False


def _is_studio_module(module: str, windows: bool) -> bool:
    return (_fold(module) if windows else module) in _TARGETS["modules"]


def _is_studio_one_liner(code: str) -> bool:
    return _TARGETS["one_liner_call"] in code and any(
        p in code for p in _TARGETS["one_liner_paths"]
    )


def is_studio_hook_command(command: object, windows: bool | None = None) -> bool:
    """True when *command* is a Dream Studio hook by exact shape. Anything that is not text is not."""
    if not isinstance(command, str):
        return False
    if windows is None:
        windows = os.name == "nt"
    words = _words(command)
    if not words or not _is_interpreter(words[0]):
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
            return _is_studio_script(word, windows)
        return _is_studio_module(value, windows) if word == "-m" else _is_studio_one_liner(value)
    return False
