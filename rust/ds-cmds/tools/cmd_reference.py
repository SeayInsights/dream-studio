"""Run a `ds` command scenario through the real Python CLI and print what it did.

The reference for `rust/ds-cmds/tests/cli_parity.rs` (recorded into `tests/golden/` by
`rust/tools/regen-golden.sh`). One scenario is one fresh home: an authority the caller has
already bootstrapped, plus the steps below, each of which acts on that home.

argv: scenario.json home

A scenario is `{"steps": [...]}`:

  {"kind": "sql", "sql": ..., "params": [...]}      seed a row in the authority
  {"kind": "write", "path": rel, "text": ...}       write a text file under the home
  {"kind": "ds", "args": [...], "stdin": text|null, "env": {...}, "home": true|false,
   "declines": bool}                                run `ds [--home HOME] ARGS`, snapshot after

A `ds` step runs `python interfaces/cli/ds.py` as a child process with `DS_FORCE_PYTHON=1` and a
clean environment (no inherited Dream Studio location, the home's `userprofile` as the user
profile), so it is the CLI a user runs and not a function call. The child never opens the
DuckDB analytics store, and this script redirects no file descriptor.

The output is `{"steps": [{"stdout", "stderr", "code", "snapshot"}]}` for the `ds` steps, with the
home replaced by `<HOME>` wherever it appears. Clock values are NOT pinned: the Rust test
normalizes timestamps and uuids on both sides (`normalize` in `tests/common/mod.rs`).
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
DS_PY = REPO / "interfaces" / "cli" / "ds.py"
scenario = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
HOME = Path(sys.argv[2])

#: Tables a command here may write, and the order their rows are compared in.
TABLES = (
    ("business_work_order_artifacts", "work_order_id, kind, instance_key"),
    ("ds_config", "key"),
    ("business_canonical_events", "event_id"),
    ("ai_canonical_events", "event_id"),
)


def cell(value):
    return value.hex() if isinstance(value, bytes) else value


def snapshot() -> dict:
    out: dict = {"tables": {}}
    with sqlite3.connect(HOME / "state" / "studio.db") as conn:
        for table, order in TABLES:
            try:
                rows = conn.execute(f"SELECT * FROM {table} ORDER BY {order}").fetchall()
            except sqlite3.OperationalError:
                rows = None
            out["tables"][table] = None if rows is None else [[cell(c) for c in r] for r in rows]
    files = HOME / "state" / "files.db"
    if files.exists():
        with sqlite3.connect(files) as conn:
            try:
                rows = conn.execute("SELECT * FROM ds_files ORDER BY name, version").fetchall()
            except sqlite3.OperationalError:
                rows = None
        out["files_db"] = None if rows is None else [[cell(c) for c in r] for r in rows]
    else:
        out["files_db"] = "absent"
    spool = HOME / "events"
    out["spool"] = {
        state: sorted(p.name for p in (spool / state).glob("*.json"))
        for state in ("spool", "processing", "processed", "failed")
        if (spool / state).is_dir()
    }
    diagnostics = HOME / "state" / "diagnostics"
    out["diagnostics"] = (
        {p.name: p.read_bytes().decode("utf-8", "replace") for p in sorted(diagnostics.glob("*"))}
        if diagnostics.is_dir()
        else None
    )
    return out


def hide(text: str) -> str:
    for shown in {str(HOME), str(HOME.resolve())}:
        text = text.replace(shown, "<HOME>").replace(json.dumps(shown)[1:-1], "<HOME>")
    return text


def clean_env(extra: dict) -> dict:
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("DS_", "DREAM_STUDIO_", "CLAUDE_"))
    }
    (HOME / "userprofile").mkdir(exist_ok=True)
    env["HOME"] = env["USERPROFILE"] = str(HOME / "userprofile")
    env["PYTHONIOENCODING"] = "utf-8"
    env["DS_FORCE_PYTHON"] = "1"
    for key, value in extra.items():
        env[key] = value.replace("{HOME}", str(HOME))
    return env


results = []
for step in scenario["steps"]:
    kind = step["kind"]
    if kind == "sql":
        with sqlite3.connect(HOME / "state" / "studio.db") as conn:
            conn.execute(step["sql"], step.get("params", []))
    elif kind == "write":
        path = HOME / step["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(step["text"], encoding="utf-8", newline="")
    elif kind == "ds":
        line = ([] if step.get("home", True) is False else ["--home", str(HOME)]) + step["args"]
        args = [a.replace("{HOME}", str(HOME)) for a in line]
        done = subprocess.run(
            [sys.executable, str(DS_PY), *args],
            env=clean_env(step.get("env", {})),
            input=(
                (step.get("stdin") or "").encode("utf-8") if step.get("stdin") is not None else b""
            ),
            capture_output=True,
            cwd=HOME,
            timeout=300,
            check=False,
        )
        if step.get("declines"):
            # Python answers the line, but only the port's refusal is compared: what Python printed
            # (a traceback, a usage text) carries this machine's paths and line endings.
            results.append({"declined": True, "code": done.returncode})
            continue
        results.append(
            {
                "stdout": hide(done.stdout.decode("utf-8", "replace")),
                "stderr": hide(done.stderr.decode("utf-8", "replace")),
                "code": done.returncode,
                "snapshot": snapshot(),
            }
        )
    else:
        raise SystemExit(f"unknown step kind {kind!r}")

print(json.dumps({"steps": results}))
