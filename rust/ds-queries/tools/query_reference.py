"""Run `ds` command lines through the Python implementation and print what it answered.

The reference for `rust/ds-queries/tests/parity.rs` (recorded into `tests/golden/` by
`rust/tools/regen-golden.sh`). The caller has bootstrapped `HOME/state/studio.db`; this applies
the scenario's seeds (`tests/seed.sql` unless it names others) to it and runs each command line as `ds --home HOME ...` with Python forced.

argv: scenario.json home
scenario.json: {"commands": [[arg, ...], ...], "seeds": ["seed.sql", ...]} (seeds optional)

Prints `[{"args": [...], "stdout": text, "code": n}, ...]`. Standard output is decoded as UTF-8
and its CRLF line endings (a Windows text-mode stream) are written as LF, so a fixture recorded
on Windows equals one recorded on Linux; the byte-level CRLF behaviour is the router install
check's. This script opens no DuckDB store and redirects no file descriptor: a reference that
does has corrupted `studio.db` on Windows before.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

scenario_file, home_arg = sys.argv[1], sys.argv[2]
scenario = json.loads(Path(scenario_file).read_text(encoding="utf-8"))
HOME = Path(home_arg)
HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
DS = REPO / "interfaces" / "cli" / "ds.py"

conn = sqlite3.connect(HOME / "state" / "studio.db")
for seed in scenario.get("seeds", ["seed.sql"]):
    conn.executescript((HERE.parent / "tests" / seed).read_text(encoding="utf-8"))
conn.commit()
conn.close()

env = {k: v for k, v in os.environ.items() if not k.startswith(("DS_", "DREAM_STUDIO_", "CLAUDE_"))}
env["HOME"] = env["USERPROFILE"] = str(HOME / "userprofile")
env["DS_FORCE_PYTHON"] = "1"
env["PYTHONIOENCODING"] = "utf-8"

results = []
for args in scenario["commands"]:
    done = subprocess.run(
        [sys.executable, str(DS), "--home", str(HOME), *args],
        env=env,
        capture_output=True,
        timeout=300,
        check=False,
    )
    results.append(
        {
            "args": args,
            "stdout": done.stdout.decode("utf-8").replace("\r\n", "\n"),
            "code": done.returncode,
        }
    )
print(json.dumps(results))
