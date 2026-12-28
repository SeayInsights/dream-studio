"""The Python reference for `ds-cli/tests/local_reads_parity.rs`.

Argument: a JSON file holding a list of scenarios (the same ones the Rust test runs through
`ds-rs ds`). For each, build a fresh home, apply the scenario's files and SQL, run the real
Python `ds` (DS_FORCE_PYTHON=1, a clean environment, `--home`) and print what it answered:

    [{"name": ..., "stdout": ..., "code": ...}, ...]

stdout has Windows line endings folded to "\\n" so a fixture recorded on Windows is the one a
Linux run compares against (the byte-for-byte line ending check is the router test's).

It never opens the DuckDB analytics store and never touches the caller's home: every scenario
runs under a temporary directory with HOME and USERPROFILE pointed into it.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
os.environ["DREAM_STUDIO_CREATE_AUTHORITY"] = "1"


def clean_env(root: Path, extra: dict[str, str]) -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("DS_", "DREAM_STUDIO_", "CLAUDE_"))
    }
    env["HOME"] = env["USERPROFILE"] = str(root / "userprofile")
    env["PYTHONIOENCODING"] = "utf-8"
    env["DS_FORCE_PYTHON"] = "1"
    env.update(extra)
    return env


def build_home(root: Path, scenario: dict) -> None:
    from core.config.sqlite_bootstrap import bootstrap_database

    (root / "userprofile").mkdir(parents=True)
    db = root / "h" / "state" / "studio.db"
    db.parent.mkdir(parents=True)
    bootstrap_database(db)
    if scenario.get("sql"):
        with sqlite3.connect(db) as conn:
            for statement in scenario["sql"]:
                conn.execute(statement)
        conn.close()
    for relative, spec in scenario.get("files", {}).items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes.fromhex(spec["hex"]) if "hex" in spec else spec["text"].encode())
    for relative in scenario.get("delete", []):
        (root / relative).unlink()


def tree(root: Path) -> dict[str, bytes | None]:
    """Every file (its bytes) and directory (None) under `root`, minus the WAL companions."""
    out: dict[str, bytes | None] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if relative.endswith(("-wal", "-shm")):
            continue
        out[relative + "/" if path.is_dir() else relative] = (
            None if path.is_dir() else path.read_bytes()
        )
    return out


def run(scenario: dict) -> dict:
    with tempfile.TemporaryDirectory(prefix="ds-ref-") as tmp:
        root = Path(tmp)
        build_home(root, scenario)
        before = tree(root)
        extra = {k: v.replace("{HOME}", str(root)) for k, v in scenario.get("env", {}).items()}
        done = subprocess.run(
            [
                sys.executable,
                str(REPO / "interfaces" / "cli" / "ds.py"),
                "--home",
                str(root / "h"),
                *scenario["words"].split(),
            ],
            cwd=REPO,
            env=clean_env(root, extra),
            capture_output=True,
            timeout=300,
            check=False,
        )
        after = tree(root)
        return {
            "name": scenario["name"],
            "stdout": done.stdout.decode("utf-8").replace("\r\n", "\n"),
            "code": done.returncode,
            "created": sorted(set(after) - set(before)),
            "changed": sorted(k for k in before if k in after and before[k] != after[k]),
        }


def main() -> None:
    scenarios = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    print(json.dumps([run(s) for s in scenarios]))


if __name__ == "__main__":
    main()
