"""Run runtime backup/restore scenarios through the Python code and print what it answered.

The reference for `rust/ds-install/tests/parity.rs` (recorded into `tests/golden/` by
`rust/tools/regen-golden.sh`).

argv: root scenario-steps-json

`root` is a directory the test already built; the working directory is set to it. Each step is

  {"cmd": "backup",        "home", "backup_dir", "execute", "now": [secs, micros]}
  {"cmd": "restore-check", "home", "backup_path"}
  {"cmd": "restore",       "home", "backup_path", "backup_dir", "execute", "force", "now": [...]}

A path starting with `@` is under `root` (`@/h` is `<root>/h`); any other is passed as written
and resolved against the working directory. `datetime.now` is pinned to the step's `now`.

The output is `[{"doc": {...}} | {"raised": ExceptionClass}]`, one per step, stopping at the
first step that raised.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, UTC
from pathlib import Path

root = Path(sys.argv[1])
steps = json.loads(sys.argv[2])
os.chdir(root)

import core.installed_productization_backup as backup_module  # noqa: E402
import core.installed_productization_shared as shared_module  # noqa: E402
from core.installed_productization import (  # noqa: E402
    backup_runtime,
    restore_runtime,
    restore_runtime_check,
)

clock = {"now": (0, 0)}


class PinnedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        secs, micros = clock["now"]
        return datetime.fromtimestamp(secs, tz or UTC).replace(microsecond=micros)


backup_module.datetime = PinnedDatetime
shared_module.datetime = PinnedDatetime


def path(text):
    if text is None:
        return None
    return str(root) + text[1:] if text.startswith("@") else text


out = []
for step in steps:
    clock["now"] = tuple(step.get("now", (0, 0)))
    try:
        if step["cmd"] == "backup":
            doc = backup_runtime(
                source_root=root,
                dream_studio_home=path(step["home"]),
                backup_dir=path(step.get("backup_dir")),
                execute=step.get("execute", False),
            )
        elif step["cmd"] == "restore-check":
            doc = restore_runtime_check(
                source_root=root,
                dream_studio_home=path(step["home"]),
                backup_path=path(step["backup_path"]),
            )
        else:
            doc = restore_runtime(
                source_root=root,
                dream_studio_home=path(step["home"]),
                backup_path=path(step["backup_path"]),
                backup_dir=path(step.get("backup_dir")),
                execute=step.get("execute", False),
                force=step.get("force", False),
            )
    except Exception as exc:  # noqa: BLE001 - the class is what the port is held to
        # Opening a directory as a file raises PermissionError on Windows and
        # IsADirectoryError elsewhere: one recorded name, so the fixture holds on both.
        name = "IsADirectoryError" if isinstance(exc, PermissionError) else type(exc).__name__
        out.append({"raised": name})
        break
    out.append({"doc": doc})

sys.stdout.write(json.dumps(out))
