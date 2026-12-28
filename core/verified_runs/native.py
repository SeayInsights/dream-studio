"""The Rust command line (``ds-rs``) as the harness uses it: function-level analysis of JavaScript, TypeScript and Rust,
and the symbol context a run starts with (``context``; the caller is ``context_packet.py``).

``pyfunctions`` reads Python with the ``ast`` module. ``ds-rs ast`` reads the other languages with tree-sitter. It is an
optional binary: when it is not found nothing here runs, and the files it would have analysed stay what they were
before, "not analysed", which the change-analysis gate reports as unverified. Set ``DS_RS_BIN`` to a binary, or put
``ds-rs`` on ``PATH``.

The files it reads were written by the provider, so each is parsed by a child process under a timeout and a size cap, never
in this one.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from core.verified_runs.pyfunctions import Changed, FunctionInfo, Rename

# What ``ds-rs ast`` reads besides Python (the extensions ``Lang::from_path`` maps).
SUFFIXES = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".tsx", ".rs")
MAX_SOURCE_BYTES = 2_000_000
TIMEOUT_S = 60.0
# The child needs to find its own libraries and nothing the provider could have set.
_ENV_NAMES = ("PATH", "PATHEXT", "SYSTEMROOT", "SystemRoot", "TEMP", "TMP")


class NativeError(Exception):
    """``ds-rs`` could not be run, or refused the file. The message is what it said."""


def binary() -> str | None:
    named = os.environ.get("DS_RS_BIN")
    if named:
        return named if Path(named).is_file() else None
    return shutil.which("ds-rs")


def available() -> bool:
    return binary() is not None


def handles(rel: str) -> bool:
    return rel.endswith(SUFFIXES)


def _run(*args: str) -> Any:
    exe = binary()
    if exe is None:
        raise NativeError("ds-rs was not found")
    env = {k: os.environ[k] for k in _ENV_NAMES if k in os.environ}
    try:
        done = subprocess.run(
            [exe, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT_S,
            env=env,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NativeError(f"ds-rs could not be run: {type(exc).__name__}") from exc
    if done.returncode != 0:
        raise NativeError(done.stderr.strip() or f"ds-rs exited {done.returncode}")
    try:
        return json.loads(done.stdout)
    except ValueError as exc:
        raise NativeError("ds-rs printed something that is not JSON") from exc


def context(root: Path, file: str, symbol: str, cache: Path | None = None) -> dict[str, Any]:
    """``ds-rs context``: the source of one function, what it calls and what calls it, as the binary printed it.

    ``file`` is relative to ``root``. With a ``cache`` file the binary re-reads only the files whose size or mtime
    changed since the cache was written. Raises ``NativeError`` when the binary is missing or refuses.
    """
    args = ["context", str(root), file, symbol]
    if cache is not None:
        args += ["--cache", str(cache)]
    out = _run(*args)
    if not isinstance(out, dict):
        raise NativeError("ds-rs printed a context packet that is not an object")
    return out


def _info(rel: str, f: dict[str, Any]) -> FunctionInfo:
    return FunctionInfo(
        path=rel,
        qualname=f["qualname"],
        lineno=f["start_line"],
        end_lineno=f["end_line"],
        params=tuple(f["params"]),
        full_hash=f["full_hash"],
        body_hash=f["body_hash"],
        fingerprint=f["fingerprint"],
        nodes=f["nodes"],
        # An older binary prints no grams: such a function is matched exactly, never as a near copy.
        grams=tuple(sorted((str(k), int(v)) for k, v in (f.get("grams") or {}).items())),
    )


def functions_of_source(rel: str, text: str) -> list[FunctionInfo] | None:
    """Every function of one file's text, or None when the file is not read (too large, or it does not parse).

    This is what the duplicate registry indexes; it never raises, because one unreadable file must not stop the index.
    """
    if len(text.encode("utf-8", "replace")) > MAX_SOURCE_BYTES:
        return None
    with tempfile.TemporaryDirectory(prefix="ds-native-") as tmp:
        p = Path(tmp) / f"source{Path(rel).suffix}"
        p.write_text(text, encoding="utf-8", newline="")
        try:
            out = _run("ast", "functions", str(p))
        except NativeError:
            return None
    return [_info(rel, f) for f in out]


def diff_source(
    rel: str, before: str | None, after: str | None
) -> tuple[list[FunctionInfo], list[Changed], list[FunctionInfo], list[Rename], str | None]:
    """Function changes of one file between two versions of its text (None: the file did not exist).

    Returns (added, changed, removed, renamed, unparsable) where ``unparsable`` is the reason the AFTER text could not be
    read, or None. A BEFORE that does not parse is treated as having no functions, as it is for Python.
    """
    suffix = Path(rel).suffix
    for text in (before, after):
        if text is not None and len(text.encode("utf-8", "replace")) > MAX_SOURCE_BYTES:
            return [], [], [], [], "the file is larger than the analyser reads"
    with tempfile.TemporaryDirectory(prefix="ds-native-") as tmp:
        paths = []
        for name, text in (("before", before), ("after", after)):
            p = Path(tmp) / f"{name}{suffix}"
            p.write_text(text or "", encoding="utf-8", newline="")
            paths.append(str(p))
        try:
            out = _run("ast", "diff", paths[0], paths[1])
        except NativeError as exc:
            if before is None or not before.strip():
                return [], [], [], [], str(exc)
            # Retry with no before: if that parses, it was the before that did not.
            empty = Path(tmp) / f"empty{suffix}"
            empty.write_text("", encoding="utf-8")
            try:
                out = _run("ast", "diff", str(empty), paths[1])
            except NativeError as again:
                return [], [], [], [], str(again)
    return (
        [_info(rel, f) for f in out["added"]],
        [
            Changed(_info(rel, c["before"]), _info(rel, c["after"]), bool(c["docs_only"]))
            for c in out["changed"]
        ],
        [_info(rel, f) for f in out["removed"]],
        [Rename(_info(rel, r["before"]), _info(rel, r["after"])) for r in out["renamed"]],
        None,
    )
