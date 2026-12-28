"""Run the activation step of `ds self-install` through the Python code and print what it left.

The reference for `rust/ds-install/tests/app_parity.rs` (recorded into `tests/golden/` by
`rust/tools/regen-golden.sh`).

argv: root steps-json

`root` is a directory the test already built, holding the home `h`; the working directory is set
to it. Each step is

  {"fn": "read_current"}
  {"fn": "activate", "app_id", "version", "sha"}     `_activate`, `current` read as self_install does

and each output entry is `{"value"}` (read_current) or `{"raised": true}`, plus `"tree"`:
every path under `h` except `bin` (the launcher names a Python environment, and is not ported) as
`"dir"`, `{"file": text}` (line ends normalised: a text-mode write is CRLF on Windows only, which
the port's test checks) or `{"link": name of the target}`.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

root = Path(sys.argv[1])
steps = json.loads(sys.argv[2])
os.chdir(root)

from core.self_install import CURRENT, _activate, _read_link  # noqa: E402

home = root / "h"
app_root = home / "app"


def tree():
    out = {}

    def walk(directory):
        for entry in sorted(os.scandir(directory), key=lambda e: e.name):
            path = Path(entry.path)
            rel = path.relative_to(home).as_posix()
            if rel == "bin":
                continue
            if entry.is_symlink() or os.path.isjunction(path):
                out[rel] = {"link": Path(os.readlink(path)).name}
            elif entry.is_dir(follow_symlinks=False):
                out[rel] = "dir"
                walk(path)
            else:
                text = path.read_bytes().decode("utf-8", "replace")
                out[rel] = {"file": text.replace("\r\n", "\n")}

    walk(home)
    return out


out = []
for step in steps:
    entry = {}
    try:
        if step["fn"] == "read_current":
            entry["value"] = _read_link(app_root / CURRENT)
        else:
            _activate(
                home,
                app_root,
                app_root / step["app_id"],
                version=step["version"],
                sha=step["sha"],
                current=_read_link(app_root / CURRENT),
                log=[],
            )
    except Exception:  # noqa: BLE001 - whether it raised is what the port is held to
        entry["raised"] = True  # the class differs by platform
    entry["tree"] = tree()
    out.append(entry)

sys.stdout.write(json.dumps(out))
