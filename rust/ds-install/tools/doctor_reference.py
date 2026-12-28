"""Run the file-reading checks of `ds doctor` through the Python code and print what they answered.

The reference for `rust/ds-install/tests/doctor_parity.rs` (recorded into `tests/golden/` by
`rust/tools/regen-golden.sh`).

argv: root steps-json

`root` is a directory the test already built; the working directory is set to it and PATH is
emptied (a checkout's code sha would otherwise ask `git`). Each step is one of

  {"fn": "dispatcher", "claude": P}          _check_dispatcher_hooks
  {"fn": "retire", "claude": P}              retire_studio_hooks
  {"fn": "failed", "home": P}                _check_failed_events
  {"fn": "stale", "home": P}                 _check_stale_dbs
  {"fn": "version", "source": P, "home": P}  _check_version_current

A path starting with `@` is under `root`. Each output entry is `{"value": ...}` or
`{"raised": ExceptionClass}`; after `retire` also `"settings"`, the file's text as written
(line ends normalised to `\n`), because the rewrite is part of the contract. Paths in the values are made
relative to the root as `<ROOT>`.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

root = Path(sys.argv[1])
steps = json.loads(sys.argv[2])
os.chdir(root)
os.environ["PATH"] = str(root)

from core.health.doctor_checks import (  # noqa: E402
    _check_dispatcher_hooks,
    _check_failed_events,
    _check_stale_dbs,
    _check_version_current,
    retire_studio_hooks,
)


def path(text):
    return Path(str(root) + text[1:]) if text.startswith("@") else Path(text)


def tidy(value):
    """Paths relative to the root, with forward slashes, whatever the platform."""
    if isinstance(value, str):
        return value.replace(str(root), "<ROOT>").replace("\\", "/")
    if isinstance(value, list):
        return [tidy(v) for v in value]
    if isinstance(value, dict):
        return {k: tidy(v) for k, v in value.items()}
    return value


out = []
for step in steps:
    entry = {}
    try:
        if step["fn"] == "dispatcher":
            entry["value"] = _check_dispatcher_hooks(path(step["claude"]))
        elif step["fn"] == "retire":
            claude = path(step["claude"])
            try:
                entry["value"] = retire_studio_hooks(claude)
            finally:
                settings = claude / "settings.json"
                text = (
                    settings.read_bytes().decode("utf-8", "replace") if settings.is_file() else None
                )
                # Line ends are the platform's (a text-mode write): the port's test checks them.
                entry["settings"] = text.replace("\r\n", "\n") if text is not None else None
        elif step["fn"] == "failed":
            entry["value"] = _check_failed_events(path(step["home"]))
        elif step["fn"] == "stale":
            value = _check_stale_dbs(path(step["home"]))
            value["stale_dbs"] = sorted(value["stale_dbs"])
            entry["value"] = tidy(value)
        else:
            entry["value"] = tidy(_check_version_current(path(step["source"]), path(step["home"])))
    except Exception as exc:  # noqa: BLE001 - the class is what the port is held to
        entry["raised"] = type(exc).__name__
    out.append(entry)

sys.stdout.write(json.dumps(out))
