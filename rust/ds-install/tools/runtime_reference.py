"""Run `ds update` / `ds repair` scenarios through the Python code and print what it answered.

The reference for `rust/ds-install/tests/runtime_parity.rs` (recorded into `tests/golden/` by
`rust/tools/regen-golden.sh`).

argv: root steps-json

`root` is a directory the test already built; the working directory is set to it and PATH is
emptied (the doctor `repair` runs asks `gh` and `git` for the state of main). Each step is

  {"cmd": "update", "home", "source", "dry_run"}
  {"cmd": "repair", "home"}

A path starting with `@` is under `root`. The output has one entry per step, stopping at the first
that raises (`{"raised": ExceptionClass}`); otherwise `{"stdout", "code", "marker"}`: what the
command printed (standard output captured at the `sys.stdout` level), the exit code, and the
installed-version marker's text afterwards (null when there is none), because a real `update`
writes it when the Python code is a source checkout.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from pathlib import Path

root = Path(sys.argv[1])
steps = json.loads(sys.argv[2])
os.chdir(root)
os.environ["PATH"] = str(root)
os.environ.pop("DREAM_STUDIO_SOURCE_ROOT", None)

from interfaces.cli.ds import REPO_ROOT  # noqa: E402
from interfaces.cli.commands.system_health import _repair_plan, _update_command  # noqa: E402


def path(text):
    return Path(str(root) + text[1:]) if text.startswith("@") else Path(text)


out = []
for step in steps:
    home = path(step["home"]).resolve()
    marker = home / "state" / "installed-version"
    marker_before = marker.read_bytes() if marker.is_file() else None
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            if step["cmd"] == "update":
                code = _update_command(
                    source_root=path(step["source"]).resolve(),
                    dream_studio_home=home,
                    dry_run=step.get("dry_run", False),
                )
            else:
                from interfaces.cli.cli_utils import _print

                code = _print(_repair_plan(source_root=REPO_ROOT, dream_studio_home=home))
    except Exception as exc:  # noqa: BLE001 - the class is what the port is held to
        out.append({"raised": type(exc).__name__})
        break
    marker_after = marker.read_bytes() if marker.is_file() else None
    marker_text = marker_after.decode("utf-8", "replace") if marker_after is not None else None
    if marker_after != marker_before:
        # A marker Python wrote went through a text-mode write: CRLF on Windows only. The fixture
        # holds the text as every platform writes it; a marker the scenario made is kept as built.
        marker_text = marker_text.replace("\r\n", "\n")
    out.append({"stdout": buffer.getvalue(), "code": code, "marker": marker_text})

sys.stdout.write(json.dumps(out))
