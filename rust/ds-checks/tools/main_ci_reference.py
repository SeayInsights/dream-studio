"""Run main-CI scenarios through the Python code and print what it answered.

The reference for `rust/ds-checks/tests/main_ci_parity.rs` (recorded into `tests/golden/` by
`rust/tools/regen-golden.sh`).

argv: scenarios.json root

A scenario is one of

  {"name", "kind": "status", "script": [...], "repo": bool, "limit": n}   core.health.main_ci.main_ci_status
  {"name", "kind": "warning", "status": {...} | null}                      main_ci_warning
  {"name", "kind": "chain", "script": [...]}                               main_ci_warning(main_ci_status(...))
  {"name", "kind": "blocks", "script": [...], "force": bool}               close_main.main_ci_blocks_close
  {"name", "kind": "repo_root", "project": id | null, "db": mode}          close_main.project_repo_root

`script` is what `subprocess.run` answers, call by call: `{"code", "stdout", "stderr"}` (a string
`code` is a return code that is not an int, a null stream is `None`, an object stream is a value
that is not text) or `{"raise": "FileNotFoundError" | "TimeoutExpired" | "OSError", "msg"}`.

The output is `[{"name", "doc"|"warning"|"blocked"|"path", "calls": [...], "raised": class|null}]`:
the commands asked for are recorded so the port is held to the same arguments, working
directory, limit and environment.

`subprocess.run` is replaced and the clock is pinned. File descriptor 1 is sent to stderr
while the repository imports (native modules print there) and the one document goes to the
real standard output.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import subprocess
import sys
import types
from pathlib import Path

scenario_file, root_arg = sys.argv[1], sys.argv[2]
ROOT = Path(root_arg)
REPO = Path("/work/repo")

sys.stdout.flush()
real_stdout = os.fdopen(os.dup(1), "w", encoding="utf-8")
os.dup2(2, 1)

sys.path.insert(0, os.getcwd())

from core.health import main_ci  # noqa: E402
from core.work_orders import close_main  # noqa: E402

NOW = _dt.datetime(2026, 12, 28, 12, 0, 0, tzinfo=_dt.UTC)


class _FixedDatetime(_dt.datetime):
    @classmethod
    def now(cls, tz=None):  # noqa: D401 - the clock
        return NOW


main_ci.datetime = _FixedDatetime


def _stream(spec):
    if isinstance(spec, dict):
        return 12345  # truthy, and not text
    return spec


def _install(script, calls):
    queue = list(script)

    def fake(argv, **kw):
        # The real `subprocess.run` refuses a non-text argument before it starts anything.
        if any(not isinstance(a, str) for a in argv):
            raise TypeError("expected str, bytes or os.PathLike object")
        cwd = kw.get("cwd")
        env = kw.get("env")
        calls.append(
            {
                "argv": list(argv),
                "cwd": None if cwd is None else ("repo" if cwd == str(REPO) else "other"),
                "timeout": kw.get("timeout"),
                "env": (
                    None
                    if env is None
                    else {k: env.get(k) for k in ("GH_TELEMETRY", "GH_NO_UPDATE_NOTIFIER")}
                ),
            }
        )
        step = queue.pop(0)
        raise_kind = step.get("raise")
        if raise_kind == "FileNotFoundError":
            raise FileNotFoundError(2, "No such file or directory")
        if raise_kind == "TimeoutExpired":
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
        if raise_kind == "OSError":
            raise OSError(step["msg"])
        return types.SimpleNamespace(
            returncode=step.get("code", 0),
            stdout=_stream(step.get("stdout", "")),
            stderr=_stream(step.get("stderr", "")),
        )

    subprocess.run = fake


_REAL_RUN = subprocess.run


def _guarded(fn):
    """`(value, raised class)`: what an exception Python lets escape looks like."""
    try:
        return fn(), None
    except Exception as exc:  # noqa: BLE001 - the class is the datum
        return None, type(exc).__name__


def run(scn):
    calls: list = []
    out: dict = {"name": scn["name"], "calls": calls, "raised": None}
    kind = scn["kind"]
    if kind in ("status", "chain", "blocks"):
        _install(scn["script"], calls)
    repo = REPO if scn.get("repo", True) else None
    if kind == "status":
        doc, out["raised"] = _guarded(
            lambda: main_ci.main_ci_status(repo_root=repo, limit=scn.get("limit", 5))
        )
        out["doc"] = doc
    elif kind == "warning":
        warning, out["raised"] = _guarded(lambda: main_ci.main_ci_warning(scn["status"]))
        out["warning"] = warning
    elif kind == "chain":

        def chain():
            return main_ci.main_ci_warning(main_ci.main_ci_status(repo_root=repo))

        warning, out["raised"] = _guarded(chain)
        out["warning"] = warning
    elif kind == "blocks":
        blocked, out["raised"] = _guarded(
            lambda: close_main.main_ci_blocks_close(REPO, force=scn["force"])
        )
        out["blocked"] = blocked
    elif kind == "repo_root":
        mode = scn["db"]
        db = {
            "db": ROOT / "authority.db",
            "empty": ROOT / "empty.db",
            "missing": ROOT / "missing.db",
            "none": None,
        }[mode]
        found, out["raised"] = _guarded(
            lambda: close_main.project_repo_root(scn["project"], db_path=db)
        )
        out["path"] = None if found is None else Path(found).relative_to(ROOT).as_posix()
    else:
        raise SystemExit(f"unknown scenario kind {kind}")
    subprocess.run = _REAL_RUN
    return out


def main():
    scenarios = json.load(open(scenario_file, encoding="utf-8"))
    results = [run(s) for s in scenarios]
    real_stdout.write(json.dumps(results))
    real_stdout.flush()


main()
