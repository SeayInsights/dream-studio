"""The Python reference for `ds-cli/tests/local_reads_parity.rs`.

Argument: a JSON file holding a list of scenarios (the same ones the Rust test runs through
`ds-rs ds`). For each, build a fresh home, apply the scenario's files and SQL, run the real
Python `ds` (DS_FORCE_PYTHON=1, a clean environment, `--home`) and print what it answered:

    [{"name": ..., "stdout": ..., "code": ...}, ...]

stdout has Windows line endings folded to "\\n" so a fixture recorded on Windows is the one a
Linux run compares against (the byte-for-byte line ending check is the router test's).

Three things Python prints differ run to run or host to host and cannot be a byte-for-byte
fixture, so a scenario names them in `volatile` and `normalize` replaces just those values
(after checking each is what it claims to be; anything else is left as printed, so a real
difference still fails the comparison). The Rust test applies the same rules to its own output:

  minted_token  a freshly minted `mcp token` (random): the printed token must be the 43
                url-safe characters `secrets.token_urlsafe(32)` gives AND be the one now stored
                in `h/state/mcp-token.json`; it becomes "<minted token>".
  interpreter   the path of the Python that ran (`sys.executable`, in the grader stub's
                command): becomes "<python>".
  host_backend  the default isolation backend (`wsl` on Windows, `docker` elsewhere) in the
                three `verified-run capabilities` fields that carry it: the backend must be the
                host's, the two defaults must agree and `provider_capabilities.claude` must be
                the matrix of that backend; the three become "<host backend>".

It never opens the DuckDB analytics store and never touches the caller's home: every scenario
runs under a temporary directory with HOME and USERPROFILE pointed into it.
"""

from __future__ import annotations

import json
import os
import re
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


TOKEN_FILE = "h/state/mcp-token.json"
HOST_BACKEND = "<host backend>"


def normalize(scenario: dict, stdout: str, root: Path) -> str:
    for kind in scenario.get("volatile", []):
        if kind == "minted_token":
            stdout = _minted_token(stdout, root)
        elif kind == "interpreter":
            for spelling in {sys.executable, json.dumps(sys.executable)[1:-1]}:
                stdout = stdout.replace(spelling, "<python>")
        elif kind == "host_backend":
            stdout = _host_backend(stdout)
        else:
            raise ValueError(f"unknown volatile kind {kind!r}")
    return stdout


def _minted_token(stdout: str, root: Path) -> str:
    try:
        doc = json.loads(stdout)
        stored = json.loads((root / TOKEN_FILE).read_text(encoding="utf-8")).get("token")
    except (ValueError, OSError):
        return stdout
    token = doc.get("token") if isinstance(doc, dict) else None
    if (
        doc.get("created") is True
        and isinstance(token, str)
        and re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
        and token == stored
    ):
        doc["token"] = "<minted token>"
        return json.dumps(doc, indent=2, sort_keys=True) + "\n"
    return stdout


def _host_backend(stdout: str) -> str:
    doc = json.loads(stdout)
    data = doc["data"]
    backend = "wsl" if os.name == "nt" else "docker"
    caps = data["provider_capabilities"]
    if not (
        data["default_provider_isolation"] == backend
        and data["default_check_isolation"] == backend
        and caps["claude"] == caps[f"claude_{backend}"]
    ):
        return stdout
    data["default_provider_isolation"] = data["default_check_isolation"] = HOST_BACKEND
    caps["claude"] = HOST_BACKEND
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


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
        stdout = done.stdout.decode("utf-8").replace("\r\n", "\n")
        return {
            "name": scenario["name"],
            "stdout": normalize(scenario, stdout, root),
            "code": done.returncode,
            "created": sorted(set(after) - set(before)),
            "changed": sorted(k for k in before if k in after and before[k] != after[k]),
        }


def main() -> None:
    scenarios = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    print(json.dumps([run(s) for s in scenarios]))


if __name__ == "__main__":
    main()
